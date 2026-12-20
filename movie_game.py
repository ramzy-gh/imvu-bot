"""Handmade emoji clues. One shuffled deck per room and collection."""
import random
import re
from room_social import local

# clue | year | acceptable titles, first is canonical
FILMS = {
    "eg": """🍯⚫🇺🇸✈️🇪🇬|2010|عسل أسود;Black Honey;asal eswed;3asal eswed;3asal eswd;3asl eswd
🐅⚫🥊🇩🇪|1984|النمر الأسود;النمر الاسود;el nemr el eswed
🏺👨‍🎓✈️🇺🇸|1998|صعيدي في الجامعة الأمريكية;صعيدي في الجامعه الامريكيه;صعيدي في الجامعة الامريكية;sa3eedy fel gam3a el amrekya
👮‍♂️👩‍💼💘🛡️|2007|تيمور وشفيقة;تيمور و شفيقة;taymour we shafika
🐘🔵💊🏥|2014|الفيل الأزرق;فيل ازرق;the blue elephant;blue elephant;el feel el azra2
🍦🏙️🎤🎸|1992|آيس كريم في جليم;ايسكريم في جليم;ice cream in gleem
👨‍🦱🏝️🐒⚽|2001|أفريكانو;افريكانو;africano
😴🍯🐝🚫|1996|النوم في العسل;el nom fel asal
👔🏢🔫🥙|1992|الإرهاب والكباب;الارهاب و الكباب;terrorism and kebab
🧑‍🍳👨‍🍳👑🏛️|2008|طباخ الريس;طباخ الرئيس
⚖️🏛️🐦🌑|1995|طيور الظلام;birds of darkness
🧑‍✈️✈️🇨🇳👶|2004|فول الصين العظيم;fool el seen el azeem
🕵️‍♂️🇪🇬🇮🇱🏢|2005|السفارة في العمارة;السفاره فالعماره;the embassy in the building
🏫👨‍🏫👨‍🎓🔥|2000|الناظر;الناظر صلاح الدين;el nazer;al nazer
👦👦👦👓😡😎|2007|كده رضا;كدا رضا;keda reda;keda rida
🏃‍♂️🚔💘🚚|2005|أبو علي;ابوعلي;abu ali
👥👥💰🔫🕶️|2015|ولاد رزق;اولاد رزق;sons of rizk;welad rizk
🥷🍕🇮🇹🚢|2005|حرب أطاليا;حرب ايطاليا;حرب اطاليا
📸😁👨‍👧🎓|1998|اضحك الصورة تطلع حلوة
🌙💑💑💑💑|2003|سهر الليالي;sahar el layali
👻🧑‍🦱❓🔫|2007|شبح;الشبح
👨‍🌾🏝️💪🔫|2007|الجزيرة;الجزيره;el gezeira
⚽🕴️💸🍀|2008|بوشكاش;booshaakash
👨‍👩‍👧‍👦🐭🏠📺|2010|عائلة ميكي;عائلة ميكى""",
    "en": """🚢🧊💔🚪|1997|Titanic;تيتانيك;титаник
🦁👑🌅🐗|1994|The Lion King;Lion King;الأسد الملك;الملك الأسد;король лев
🕷️🧑🕸️🏙️|2002|Spider-Man;Spiderman;سبايدر مان;سبايدرمان;человек паук
🏠👦🎄🪤|1990|Home Alone;وحيد في المنزل;هوم الون;один дома
🦖🦕🏝️🚙|1993|Jurassic Park;جوراسيك بارك;парк юрского периода
💊🔴🔵🕶️|1999|The Matrix;Matrix;ماتريكس;матрица
🌀😴🏙️🔄|2010|Inception;انسيبشن;بداية;начало
🤡🎭🪜💃|2019|Joker;The Joker;جوكر;الجوكر;джокер
🐠🔎🌊🐢|2003|Finding Nemo;Nemo;البحث عن نيمو;نيمو;в поисках немо
👨‍🚀🌽🪐⌚|2014|Interstellar;انترستيلر;انترستيلار;интерстеллар
🐼🥋🍜|2008|Kung Fu Panda;كونغ فو باندا;كونج فو باندا;кунг фу панда
🧙‍♂️💍🌋🧝‍♂️|2001|The Lord of the Rings;Lord of the Rings;LOTR;سيد الخواتم;властелин колец;the fellowship of the ring
🏴‍☠️⚓🦜🌊|2003|Pirates of the Caribbean;قراصنة الكاريبي;пираты карибского моря
🧊👭⛄❄️|2013|Frozen;فروزن;ملكة الثلج;холодное сердце
👽🚲🌕☎️|1982|E.T.;ET;ET the Extra Terrestrial;инопланетянин
💻👨‍🎓📘👥|2010|The Social Network;Social Network;الشبكة الاجتماعية;социальная сеть
🦇🌃🤡🃏|2008|The Dark Knight;Dark Knight;فارس الظلام;темный рыцарь
🍫🏭🎩🎫|2005|Charlie and the Chocolate Factory;تشارلي ومصنع الشوكولاتة;чарли и шоколадная фабрика
🐀👨‍🍳🍲🇫🇷|2007|Ratatouille;راتاتوي;الفار الطباخ;рататуй
🚗⚡🕰️🛹|1985|Back to the Future;العودة إلى المستقبل;назад в будущее
🦈🌊🏊🚤|1975|Jaws;الفك المفترس;челюсти
🎈🏠👴👦|2009|Up;فوق;вверх
👦⚡👓🦉🏰|2001|Harry Potter;هاري بوتر;гарри поттер;Harry Potter and the Philosopher's Stone;Harry Potter and the Sorcerer's Stone
👩‍🚀🌍🛰️🪂|2013|Gravity;جاذبية;гравитация""",
    "ru": """🛁🍾✈️🏠🎄|1975|Ирония судьбы;Ирония судьбы или С лёгким паром;Ирония судьбы или С легким паром;The Irony of Fate
💎💪🚢🍌|1968|Бриллиантовая рука;The Diamond Arm
👨‍🔬⏳👑🏢|1973|Иван Васильевич меняет профессию;Иван Васильевич;Ivan Vasilievich Changes Profession
🏔️👩‍🎓🫏💍|1966|Кавказская пленница;Кавказская пленница или Новые приключения Шурика
🏢📊💐❤️|1977|Служебный роман;Office Romance
🚇🏙️😭🚫|1979|Москва слезам не верит;Moscow Does Not Believe in Tears
🍊📦🐊👂|2023|Чебурашка;Cheburashka
🧑‍🎓🏗️🐕Ы|1965|Операция Ы;Операция Ы и другие приключения Шурика
🛁✈️🎄2️⃣|2007|Ирония судьбы Продолжение;Ирония судьбы 2
🏒🥅🇨🇦1️⃣7️⃣|2013|Легенда 17;Легенда №17;Legend 17
🌳🎄📞🇷🇺|2010|Ёлки;Елки;Yolki
👨‍🚀🚀🌌🧑‍🚀|2017|Время первых;The Spacewalker"""
}

COLLECTIONS = {
    "eg": "eg egypt egyptian ar arabic مصري مصرية مصرى عربي مصر египет".split(),
    "en": "en english us hollywood انجليزي اجنبي أجنبي هوليوود английский".split(),
    "ru": "ru russian русский русские روسيا روسي".split(),
    "mix": "mix all mixed الكل كله микс все".split()
}


def title_key(text):
    return re.sub(r"[\W_]", "", text.casefold().replace("ё", "е"))


class Movies:
    def __init__(self):
        self.decks = {}
        self.last = None

    def next(self, arg, lang):
        source = next((k for k, options in COLLECTIONS.items() if arg.lower() in options), None)
        if not arg:
            source = {"ar": "eg", "ru": "ru"}.get(lang, "en")
        if not source:
            return None
        deck = self.decks.setdefault(source, [])
        if not deck:
            for country, rows in FILMS.items():
                if source in (country, "mix"):
                    deck.extend((country, line) for line in rows.splitlines())
            random.shuffle(deck)
        if deck[-1] == self.last and len(deck) > 1:
            deck[0], deck[-1] = deck[-1], deck[0]
        self.last = country, row = deck.pop()
        emoji, year, names = row.split("|")
        titles = names.split(";")
        label = {"eg": local(lang, "Egyptian", "مصري", "Египет"),
                 "en": local(lang, "Hollywood", "أجنبي", "Голливуд"),
                 "ru": local(lang, "Russian", "روسي", "Россия")}[country]
        return emoji, year, titles, label
