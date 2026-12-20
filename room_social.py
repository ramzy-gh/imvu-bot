"""Room-local party games. Never send the roster to an AI service."""
import asyncio
import os
from collections import OrderedDict, deque
from pathlib import Path
import json
import logging
import sqlite3
from contextlib import contextmanager, closing

LOG = logging.getLogger("ramsei.memory")
import random
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher

import aiohttp

STARTED = datetime.now(timezone(timedelta(hours=5)))


def restart_notice():
    return f"Ramsei is here! Bot restarted at {STARTED:%H:%M on %d %b %Y} (Yekaterinburg time, UTC+5)."


def local(lang, en, ar, ru):
    return {"ar": ar, "ru": ru}.get(lang, en)


def similar(a, b):
    def key(s):
        return re.sub(r"[\W_]+", "", s.casefold())[:300]
    return SequenceMatcher(None, key(a), key(b), autojunk=False).ratio() >= .80


def hint(info):
    gender = str(info.get("gender") or info.get("gender_id") or "").lower()
    if gender in {"male", "m", "female", "f"}:
        return gender[0]
    if gender and gender not in {"unknown", "none"}:
        return None
    # A weak game hint only. Avoid substring matches like Ali in Alicia.
    for field in ("display_name", "username"):
        name = unicodedata.normalize("NFKC", str(info.get(field) or "")).casefold()
        name = re.sub(r"^guest_", "", name)
        words = set(re.findall(r"[^\W\d_]+", name))
        f = words.intersection("amina amena aminaah sara sarah salma noura mona maryam mariam hana nada layla laila anna olga katya maria lisa emma sofia jessica christina амина маша анна оля катя лена настя امينه امينة أمينة أمينه سارة ساره سلمى مريم ندى منى نورا ليلى هنا".split())
        m = words.intersection("mohamed mohammad mohammed ahmed omar ramzy ramsei tamer ali hassan karim khaled youssef mostafa mahmoud john david james mike ivan alexey иван дима сергей олег антон محمد احمد أحمد علي عمر حسن كريم خالد يوسف مصطفى محمود تامر رمزي".split())
        if f or m:
            return ("f" if f else "m") if not (f and m) else None


# Require a playful comparison, not every question starting with "who".
WHO = re.compile(r"\b(who|which|кто|кого|какой|какая|مين|من|meen|min)\b", re.I)
TRAIT = re.compile(r"\b(sexiest|sexist|hottest|cutest|prettiest|funniest|smartest|coolest|nicest|best|most|loudest|quietest|sweetest|craziest|handsomest|сам\w+|[اأ]حلى|[اأ]حلي|[اأ]جمل|[اأ]شطر|[اأ]ذكى|[اأ]ذكي|[اأ]كتر|[اأ]كثر|[اأ]روش|[اأ]جمد|[اأ]حسن|a7la|agma[dl])\b", re.I)
GUYS = re.compile(r"\b(guy[s]?|man|men|boy[s]?|male|dude[s]?|ولد|شاب|راجل|الشباب|الولاد|парень|парней|мужчин\w*|парн[ия]|walad)\b", re.I)
GIRLS = re.compile(r"\b(girl[s]?|woman|women|female|lady|ladies|بنت|واحده|واحدة|البنات|دевушк\w*|девчон\w*|девочек|bent)\b", re.I)


def party_question(text):
    return bool(WHO.search(text) and TRAIT.search(text))


class Roster:
    def __init__(self, bot):
        self.bot = bot
        self.cache = {}
        self.last = {}
        self.slots = asyncio.Semaphore(3)

    def present(self, uid):
        b = self.bot
        return uid != b.user_id and uid in b.members and b.allowed_in_room(uid)

    def remember(self, uid, info):
        name = info.get("username")
        if isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9_]{1,40}", name):
            self.cache[uid] = (time.monotonic(), name, hint(info))

    async def lookup(self, uid):
        if not self.present(uid):
            return
        if uid in self.cache and time.monotonic() - self.cache[uid][0] < 600:
            return
        async with self.slots:
            try:
                path = "/user/user-" + str(uid)
                data = await self.bot.api("GET", path)
                info = data["denormalized"]["https://api.imvu.com" + path]["data"]
                if self.present(uid) and isinstance(info, dict):
                    self.remember(uid, info)
            except (RuntimeError, ValueError, KeyError, TypeError, OSError, aiohttp.ClientError, asyncio.TimeoutError):
                return

    async def pick(self, text, lang):
        male, female = bool(GUYS.search(text)), bool(GIRLS.search(text))
        group = ("m" if male else "f") if male != female else None
        self.cache = {u: p for u, p in self.cache.items() if self.present(u)}
        ids = [u for u in self.bot.members if self.present(u)]
        random.shuffle(ids)
        try:
            await asyncio.wait_for(asyncio.gather(*(self.lookup(u) for u in ids[:30])), 5)
        except asyncio.TimeoutError:
            pass
        pool = [u for u, (_, name, g) in self.cache.items() if self.present(u) and (not group or group == g)]
        if not pool:
            return local(lang, "No clear match here. Try !pick for anyone in the room.",
                         "مش لاقي حد مطابق دلوقتي. اكتب !pick أختار من الروم كلها.",
                         "Не нашёл подходящих кандидатов. Напиши !pick для выбора из всей комнаты.")
        uid = random.choice([u for u in pool if u != self.last.get(group)] or pool)
        self.last[group] = uid
        name = "@" + self.cache[uid][1]
        return random.choice(local(lang,
            [f"My vote goes to {name}. I will be taking no questions 😂", f"{name}, easy. Who's arguing?", f"Plot twist… it's {name} 👀"],
            [f"صوتي لـ {name} واللي معترض يجيب اتنين شهود 😂", f"بيننا كده؟ {name} من غير تفكير 👀", f"النتيجة طلعت… {name}، اقفلوا التصويت 😂"],
            [f"Мой голос за {name}. Возражения есть? 😂", f"Однозначно {name} 👀", f"И победитель… {name}! Аплодисменты!"]))


def draw(deck, bank):
    if not deck:
        deck.extend(random.sample(bank, len(bank)))
    return deck.pop()


JOKE_REQUEST = re.compile(r"^(?:(?:please )?(?:tell (?:me |us )?|give me )?(?:another |a |one more )?joke|(?:قول(?:ي|نا|لي)? |هات |احكي(?:لي|لنا)? )?(?:نكته|نكتة)(?: تاني[هة])?|(?:расскажи |ещё )?(?:анекдот|шутку))$", re.I)
TOPICS = "a DJ with terrible timing|a suspiciously quiet group chat|a forgotten microphone|a jealous GPS|a cat on a video call|a dramatic elevator|an avatar stuck dancing|a midnight snack|a useless superpower|an overconfident alarm clock|an awkward first date|a family group chat|an exhausted phone battery|a job interview|a dramatic football fan|a very literal waiter|a gym membership|a voice note|an unlucky magician|a slow WiFi connection|an online shopping disaster|a talking fridge|an impatient passenger|a lazy detective".split("|")

ROAST = re.compile(r"\b(idiot|stupid|trash|dumb\w*|loser|useless|fuck you|shut up|bitch|clown|غبي|غبى|عبيط|حمار|اهبل|أهبل|فاشل|كلب|زفت|خرا|كس[مك]\w*|غبيي+|туп\w*|дурак|идиот|заткнись|дебил|лох|puta|estúpido|connard|abruti|salak|ghaby|8aby|7mar)\b", re.I)

COMEBACKS = {
    "ar": ["ده آخر إصدار من الشتيمة ولا لسه بتنزل التحديث؟", "يا ساتر، كل ده عشان مقلتش حاضر؟ 😂", "لو دي قفشة رجّعها للميّه لسه صغيرة.", "إنت كاتبها بإيدك ولا الكيبورد عطس؟", "استنى أسجلها… أول مرة أشوف حد بيخسر خناقة مع سماعة.", "جرب تاني، المرة دي شغّل الخيال قبل المايك."],
    "ru": ["Это был наезд или проверка микрофона?", "Ты так долго печатал ради этого? 😂", "У меня даже ошибки пооригинальнее.", "Попробуй ещё раз, я пока выключу автоподсказки.", "Запишем это как разминку.", "А теперь то же самое, но с фантазией."],
    "en": ["Was that a roast or a mic check?", "All that typing and you sent the loading screen?", "You brought a spoon to a sword fight.", "Hang on, my error messages have better timing.", "I'll count that as a warm-up.", "Your autocorrect owes you an apology."]}

# A complete offline deck per language, including Russian.
EXTRA = """I tried to leave IMVU early. My avatar is still saying bye.|قلت همشي بدري من الروم. الأفاتار لسه بيسلّم على الناس.|Сказал, что ухожу из комнаты. Аватар уже час со всеми прощается.
My fridge light broke. Now my midnight snacks are undercover operations.|لمبة التلاجة اتحرقت. بقيت باكل بالليل في مهمة سرية.|В холодильнике перегорела лампочка. Ночной перекус стал спецоперацией.
Our DJ took requests. Apparently they were just suggestions.|الدي جي قال اطلبوا اللي تحبوه. طلع بيعمل استطلاع رأي.|Диджей принимает заявки. Видимо, просто для статистики.
I set my alarm to my favourite song. Now I hate it in three seconds flat.|خليت أغنيتي المفضلة منبه. كرهتها قبل ما المطرب يدخل.|Поставил любимую песню на будильник. Теперь ненавижу даже вступление.
My cat walked across my keyboard and got promoted to room admin.|القط مشي عالكيبورد. دلوقتي هو أدمن وأنا مستنيه يفك البلوك.|Кот прошёлся по клавиатуре. Теперь он админ, а я жду разбана.
I bought a fitness watch. It asked if I was still wearing it.|اشتريت ساعة رياضية. بعد يومين سألتني إنت لسه لابسني؟|Купил фитнес-браслет. Через два дня он спросил, точно ли я его ношу.
My GPS said turn right. Dad said left. Now they're both recalculating.|الجي بي إس قال يمين وأبويا قال شمال. دلوقتي الاتنين بيحسبوها من الأول.|Навигатор сказал направо, папа налево. Теперь оба перестраивают маршрут.
I sent a voice note saying 'long story short'. It has chapters.|بعت فويس بدأته بالمختصر المفيد. الواتس قسمه مواسم.|Начал голосовое со слов «если коротко». Теперь у него три сезона.
My phone has facial recognition. At 7 AM it wants a second opinion.|الموبايل بيفتح بوشي، بس الصبح بيقولي هات حد يشهد إنك إنت.|По утрам телефон узнаёт меня в лицо, но на всякий случай просит свидетеля.
I asked for a sign to start saving. My card declined.|طلبت إشارة إني أبدأ أوفر. الكارت اترفض.|Попросил знак, что пора экономить. Банк отклонил платёж.
My avatar has 86 jackets. I wear the same hoodie to buy them.|عندي ٨٦ جاكت على إمفيو. اشتريتهم كلهم وأنا لابس نفس الترنج.|У аватара 86 курток. Все куплены в одной и той же пижаме.
I joined a silent retreat. Turns out my mic was muted.|دخلت روم تأمل، بعد ساعة اكتشفت إني عامل ميوت.|Записался на курс молчания. Оказалось, просто микрофон был выключен.
Tried cooking by ear. The smoke alarm says it's ready.|قلت هطبخ بالسّمع. جهاز إنذار الحريق قالي الأكل استوى.|Готовлю на слух. Сработала пожарная сигнализация — значит, готово.
The group chat voted to meet at eight. At nine we're still voting which eight.|اتفقنا نتقابل الساعة تمانية. الساعة تسعة لسه بنحدد تمانية أنهي يوم.|Договорились встретиться в восемь. В девять уточняем, какого числа.
My laptop asked me to close a few tabs. I closed the one with my homework.|اللابتوب طلب أقفل شوية صفحات. قفلت صفحة المذاكرة عشان صحته.|Ноутбук попросил закрыть лишние вкладки. Начал с диплома.
My neighbour knows every song I play. Today he requested silence.|جاري حفظ كل الأغاني اللي بشغلها. النهارده طلب دقيقة صمت.|Сосед выучил весь мой плейлист. Сегодня заказал минуту тишины.""".splitlines()


def offline_jokes(lang):
    index = {"ar": 1, "ru": 2}.get(lang, 0)
    return [line.split("|")[index] for line in EXTRA]


class MemoryDB:
    """One bounded row per account and room, in the existing deployment namespace."""
    def __init__(self):
        self.url = os.getenv("DATABASE_URL", "").strip()
        self.path = Path(os.getenv("DATA_DIR", "/app/data")) / "ramsei" / "social.sqlite3"
        self.namespace = os.getenv("STATE_NAMESPACE", "ramsei-" + os.getenv("IMVU_ROOM_ID", "330286535-177"))
        self.ready = False

    @contextmanager
    def connect(self):
        if self.url:
            import psycopg
            options = psycopg.conninfo.conninfo_to_dict(self.url)
            with psycopg.connect(self.url, connect_timeout=5, sslmode=options.get("sslmode", "require"),
                                  options="-c statement_timeout=5000") as db:
                yield db
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
                yield db

    def execute(self, room=None, uid=None, value=None, write=False):
        try:
            with self.connect() as db:
                if not self.ready:
                    db.execute("CREATE TABLE IF NOT EXISTS ramsei_social_memory ("
                               "namespace TEXT, room TEXT, uid TEXT, payload TEXT NOT NULL, "
                               "PRIMARY KEY(namespace, room, uid))")
                    db.commit()
                    self.ready = True
                if room is None:
                    db.execute("SELECT 1 FROM ramsei_social_memory LIMIT 1").fetchone()
                    return
                args = (self.namespace, room, uid)
                where = " WHERE namespace=? AND room=? AND uid=?"
                def run(sql, params):
                    return db.execute(sql.replace("?", "%s") if self.url else sql, params)
                if not write:
                    row = run("SELECT payload FROM ramsei_social_memory" + where, args).fetchone()
                    return json.loads(row[0]) if row else {}
                if value is None:
                    run("DELETE FROM ramsei_social_memory" + where, args)
                else:
                    run("INSERT INTO ramsei_social_memory(namespace, room, uid, payload) VALUES(?,?,?,?) "
                        "ON CONFLICT(namespace,room,uid) DO UPDATE SET payload=excluded.payload",
                        args + (json.dumps(value, ensure_ascii=False),))
        except Exception as error:
            LOG.warning("Social memory unavailable (%s)", type(error).__name__)
            raise OSError("Memory unavailable") from None


def check_memory():
    db = MemoryDB()
    try:
        db.execute()
        LOG.info("Social memory ready: %s", "PostgreSQL" if db.url else "SQLite")
    except OSError:
        LOG.warning("Social memory will retry on next interaction")


class RoomMemory:
    def __init__(self, room):
        self.room = room
        self.events = OrderedDict()
        self.notes = {}
        self.db = MemoryDB() if room else None
        self.lock = asyncio.Lock()

    async def _load(self, key):
        if key not in self.events:
            data = await asyncio.to_thread(self.db.execute, self.room, key) if self.db else {}
            self.events[key] = deque(data.get("events", []), maxlen=10)
            if data.get("note"):
                self.notes[key] = data["note"]
            while len(self.events) > 100:
                old, _ = self.events.popitem(last=False)
                self.notes.pop(old, None)
        self.events.move_to_end(key)

    async def load(self, uid):
        async with self.lock:
            await self._load(str(uid))

    async def save(self, key):
        if self.db:
            data = {"note": self.notes.get(key), "events": list(self.events[key])}
            await asyncio.to_thread(self.db.execute, self.room, key, data, True)

    async def record(self, uid, kind, value):
        key = str(uid)
        async with self.lock:
            try:
                await self._load(key)
                self.events[key].append((kind, str(value)[:150]))
                await self.save(key)
            except OSError:
                # A DB outage must never interrupt music, games or chat.
                return

    async def update(self, uid, value):
        key = str(uid)
        async with self.lock:
            if not value:
                if self.db:
                    await asyncio.to_thread(self.db.execute, self.room, key, None, True)
                self.events.pop(key, None)
                self.notes.pop(key, None)
                return
            await self._load(key)
            self.notes[key] = value[:160]
            try:
                await self.save(key)
            except OSError:
                self.events.pop(key, None)
                self.notes.pop(key, None)
                raise

    def context(self, uid):
        key = str(uid)
        events = list(self.events.get(key, []))
        return json.dumps({"saved": self.notes.get(key), "recent": events}, ensure_ascii=False) if events or key in self.notes else ""

    def recall(self, uid, lang, kind=None):
        items = []
        if not kind and str(uid) in self.notes:
            items.append(local(lang, "Saved", "فاكر", "Запомнил") + ": " + self.notes[str(uid)])
        seen = set()
        for event, val in reversed(self.events.get(str(uid), [])):
            if (kind and event != kind) or event in seen:
                continue
            seen.add(event)
            label = {"song": local(lang, "Requested", "طلبت", "Твой трек"),
                     "chat": local(lang, "You said", "قلتلي", "Твои слова"),
                     "win": local(lang, "Solved", "جاوبت صح", "Верный ответ")}[event]
            items.append(label + ": " + val[:95])
        return " • ".join(items)[:390] or local(lang, "Nothing saved for you here yet.", "لسه مفيش حاجة فاكرها ليك هنا.", "Пока ничего не помню о тебе здесь.")
