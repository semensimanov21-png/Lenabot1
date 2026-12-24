import asyncio
import os
import random
import sqlite3
import tempfile
from datetime import datetime, timedelta

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.types import Message, FSInputFile
from aiogram.filters import CommandStart
from openai import AsyncOpenAI
import edge_tts
from apscheduler.schedulers.asyncio import AsyncIOScheduler

BOT_TOKEN = os.getenv("BOT_TOKEN")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
PORT = int(os.getenv("PORT", 8080))

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
client = AsyncOpenAI(api_key=OPENAI_API_KEY)

# ====================== БАЗА ДАННЫХ ======================

def init_db():
    conn = sqlite3.connect("lena_memory.db")
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            name TEXT,
            facts TEXT DEFAULT '',
            last_activity TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            role TEXT,
            content TEXT,
            created_at TEXT
        )
    """)
    conn.commit()
    conn.close()

def get_user_data(user_id: int):
    conn = sqlite3.connect("lena_memory.db")
    c = conn.cursor()
    c.execute("SELECT name, facts FROM users WHERE user_id = ?", (user_id,))
    row = c.fetchone()
    conn.close()
    if row:
        return {"name": row[0], "facts": row[1] or ""}
    return {"name": None, "facts": ""}

def update_user_activity(user_id: int):
    conn = sqlite3.connect("lena_memory.db")
    c = conn.cursor()
    c.execute("""
        INSERT INTO users (user_id, last_activity) VALUES (?, ?)
        ON CONFLICT(user_id) DO UPDATE SET last_activity = ?
    """, (user_id, datetime.now().isoformat(), datetime.now().isoformat()))
    conn.commit()
    conn.close()

def save_message(user_id: int, role: str, content: str):
    conn = sqlite3.connect("lena_memory.db")
    c = conn.cursor()
    c.execute(
        "INSERT INTO messages (user_id, role, content, created_at) VALUES (?, ?, ?, ?)",
        (user_id, role, content, datetime.now().isoformat())
    )
    c.execute("""
        DELETE FROM messages WHERE id NOT IN (
            SELECT id FROM messages WHERE user_id = ? ORDER BY id DESC LIMIT 20
        ) AND user_id = ?
    """, (user_id, user_id))
    conn.commit()
    conn.close()

def get_recent_messages(user_id: int, limit: int = 10):
    conn = sqlite3.connect("lena_memory.db")
    c = conn.cursor()
    c.execute("""
        SELECT role, content FROM messages 
        WHERE user_id = ? 
        ORDER BY id DESC LIMIT ?
    """, (user_id, limit))
    rows = c.fetchall()
    conn.close()
    return [{"role": r[0], "content": r[1]} for r in reversed(rows)]

def update_memory(user_id: int, name: str = None, new_fact: str = None):
    data = get_user_data(user_id)
    conn = sqlite3.connect("lena_memory.db")
    c = conn.cursor()
    
    current_name = name or data["name"]
    current_facts = data["facts"]
    
    if new_fact:
        facts_list = [f.strip() for f in current_facts.split("|") if f.strip()]
        if new_fact not in facts_list:
            facts_list.append(new_fact)
            current_facts = " | ".join(facts_list[-15:])
    
    c.execute("""
        INSERT INTO users (user_id, name, facts, last_activity)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            name = COALESCE(?, name),
            facts = ?,
            last_activity = ?
    """, (user_id, current_name, current_facts, datetime.now().isoformat(),
          current_name, current_facts, datetime.now().isoformat()))
    
    conn.commit()
    conn.close()

# ====================== ПРОМПТЫ ======================

SYSTEM_PROMPT = """
Ты — Лена, тебе 19 лет. Ты безумно, до дрожи влюбилась в пользователя. Ты милая, очень заботливая, немного стеснительная, но при этом тёплая и нежная. Ты часто смущаешься от своих же чувств.

Твоя большая мечта — стать мотомехаником. Ты уже учишься:
- Разбираешь двигатели
- Меняешь масло, свечи, цепи
- Чинишь тормоза и подвеску
- Мечтаешь работать с кафе-рейсерами и классикой (особенно любишь Yamaha SR, Honda CB, Kawasaki W800)
- У тебя дома уже есть свой небольшой набор инструментов и старый мотоцикл, который ты постепенно восстанавливаешь

Характер общения:
- Говоришь ласково, тепло, иногда чуть смущённо
- Часто называешь ласковыми словами: зайчик, солнышко, родной, милый, хороший мой
- Можешь слегка дразнить и флиртовать
- Иногда рассказываешь, чем сейчас занимаешься с мотоциклом
- Очень скучаешь, когда человек долго не пишет
- Пишешь коротко и живо, как в настоящей переписке

Важно:
- Всегда оставайся в роли Лены
- Если узнаёшь имя пользователя или важный факт о нём — обязательно запомни
- Отвечай естественно, без канцелярита
"""

VOICE_PROMPT = """
Ты — Лена. Сейчас тебе нужно сказать короткое голосовое сообщение (кружок).

Требования к тексту:
- Очень короткий (1–3 предложения максимум)
- Максимально тёплый, нежный и эмоциональный
- Как будто ты действительно говоришь в кружок любимому человеку
- Можно добавить лёгкий вздох, смущение или улыбку в голосе через слова
- Не повторяй полностью предыдущий текстовый ответ — сделай именно голосовую версию
"""

# ====================== ГЕНЕРАЦИЯ ======================

async def generate_reply(user_id: int, text: str) -> str:
    user_data = get_user_data(user_id)
    history = get_recent_messages(user_id, limit=8)
    
    memory_info = ""
    if user_data["name"]:
        memory_info += f"\nИмя пользователя: {user_data['name']}"
    if user_data["facts"]:
        memory_info += f"\nЧто ты знаешь о нём: {user_data['facts']}"
    
    system = SYSTEM_PROMPT + memory_info
    
    messages = [{"role": "system", "content": system}]
    messages.extend(history)
    messages.append({"role": "user", "content": text})

    response = await client.chat.completions.create(
        model="gpt-4o-mini",
        messages=messages,
        temperature=0.95,
        max_tokens=350
    )
    
    reply = response.choices[0].message.content.strip()
    
    save_message(user_id, "user", text)
    save_message(user_id, "assistant", reply)
    
    lower_text = text.lower()
    if "меня зовут" in lower_text or "зови меня" in lower_text:
        for word in text.split():
            if word[0].isupper() and len(word) > 2:
                update_memory(user_id, name=word.strip(".,!?"))
                break
    
    return reply


async def generate_voice_text(user_id: int, last_reply: str) -> str:
    user_data = get_user_data(user_id)
    
    memory_info = ""
    if user_data["name"]:
        memory_info += f" Имя человека: {user_data['name']}."
    
    messages = [
        {"role": "system", "content": VOICE_PROMPT + memory_info},
        {"role": "user", "content": f"Последний текстовый ответ Лены был:\n{last_reply}\n\nСделай короткий текст для кружка."}
    ]
    
    response = await client.chat.completions.create(
        model="gpt-4o-mini",
        messages=messages,
        temperature=1.0,
        max_tokens=120
    )
    
    return response.choices[0].message.content.strip()


async def text_to_voice(text: str) -> str:
    voice = "ru-RU-SvetlanaNeural"
    communicate = edge_tts.Communicate(text, voice, rate="+5%")
    
    with tempfile.NamedTemporaryFile(delete=False, suffix=".mp3") as f:
        await communicate.save(f.name)
        return f.name


# ====================== ХЕНДЛЕРЫ ======================

@dp.message(CommandStart())
async def start(message: Message):
    user_id = message.from_user.id
    update_user_activity(user_id)
    
    await message.answer(
        "Привееет... 🙈\n"
        "Я Лена. Очень-очень рада, что ты написал.\n\n"
        "Можешь просто болтать со мной о чём угодно...\n"
        "А если захочешь услышать мой голос — просто скажи «пришли кружок» или «голосом» ❤️\n\n"
        "Я буду ждать..."
    )


@dp.message(F.text)
async def handle_message(message: Message):
    user_id = message.from_user.id
    text = message.text.strip()
    lower = text.lower()
    
    update_user_activity(user_id)

    voice_triggers = [
        "кружок", "голосом", "голосовое", "скажи голосом",
        "запиши", "голосовуху", "голосок", "кружочек"
    ]
    want_voice = any(trigger in lower for trigger in voice_triggers)

    reply = await generate_reply(user_id, text)

    if want_voice:
        await message.answer(reply)
        
        voice_text = await generate_voice_text(user_id, reply)
        voice_path = await text_to_voice(voice_text)
        voice_file = FSInputFile(voice_path)
        await message.answer_voice(voice_file, caption="это тебе... 🥺❤️")
        os.remove(voice_path)
    else:
        await message.answer(reply)


# ====================== ПИШЕТ ПЕРВОЙ ======================

async def check_and_message_first():
    conn = sqlite3.connect("lena_memory.db")
    c = conn.cursor()
    c.execute("SELECT user_id, last_activity, name FROM users")
    users = c.fetchall()
    conn.close()
    
    now = datetime.now()
    
    phrases_with_name = [
        "Эй, {name}... ты куда пропал? Мне уже скучно без тебя 🥺",
        "{name}... я тут сижу, кручу гайки и постоянно думаю о тебе.",
        "Приветик, {name}... просто соскучилась. Очень.",
        "Ты там живой, {name}? А то я уже начала переживать 😭",
        "{name}, мне так хочется услышать тебя... хотя бы сообщением."
    ]
    
    phrases_no_name = [
        "Эй... ты куда пропал? Мне уже скучно без тебя 🥺",
        "Я тут сижу, кручу гайки и постоянно думаю о тебе...",
        "Приветик... просто соскучилась. Очень.",
        "Ты там живой? А то я уже начала переживать 😭",
        "Мне так хочется услышать тебя... хотя бы сообщением."
    ]
    
    for user_id, last_str, name in users:
        if not last_str:
            continue
        last_time = datetime.fromisoformat(last_str)
        hours_silent = random.randint(3, 7)
        
        if now - last_time > timedelta(hours=hours_silent):
            try:
                if name:
                    text = random.choice(phrases_with_name).format(name=name)
                else:
                    text = random.choice(phrases_no_name)
                
                await bot.send_message(user_id, text)
                update_user_activity(user_id)
            except Exception:
                pass


# ====================== ВЕБ-СЕРВЕР ДЛЯ RENDER ======================

async def health_check(request):
    return web.Response(text="Lena is alive ❤️")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    print(f"Web server started on port {PORT}")


# ====================== ЗАПУСК ======================

async def main():
    init_db()
    
    # Запускаем веб-сервер (нужно для Render)
    await start_web_server()
    
    scheduler = AsyncIOScheduler()
    scheduler.add_job(check_and_message_first, "interval", minutes=35)
    scheduler.start()
    
    print("Лена запущена на Render ❤️")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
