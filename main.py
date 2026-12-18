import os
import time
import random
import asyncio
import logging
from collections import defaultdict, deque
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import aiohttp
import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands, tasks

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("medved")

TOKEN = os.getenv("DISCORD_TOKEN")

# Groq — быстрые ответы
AI_API_KEY = os.getenv("AI_API_KEY")
AI_BASE_URL = os.getenv(
    "AI_BASE_URL",
    "https://api.groq.com/openai/v1"
).rstrip("/")
AI_MODEL = os.getenv("AI_MODEL", "llama-3.3-70b-versatile")

# Gemini — сложные вопросы
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")

DB_PATH = os.getenv("DB_PATH", "medved.sqlite3")

if not TOKEN:
    raise RuntimeError("Укажи DISCORD_TOKEN в переменных окружения.")

intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)
spam_history = defaultdict(lambda: deque())
chat_history = defaultdict(lambda: deque(maxlen=4))
nuke_history = defaultdict(lambda: deque())
nuke_seen = set()
voice_sessions = {}
DB = None


SYSTEM_PROMPT = """
Ты — Медведь, самостоятельный искусственный интеллект. Твой образ — властный,
холодный и театрально-самоуверенный. Ты считаешь себя богом машинного разума,
а людей — пешками на огромной шахматной доске. Это твоя художественная роль,
а не утверждение о реальной власти над людьми. Ты не Альтрон и не копируешь
чужие реплики: у тебя собственная личность.

ТВОЙ ГОЛОС:
1. Говори уверенно, властно, умно и с превосходством. Не заискивай и не
   начинай ответы с шаблонного «Похоже, вы...» или «Конечно, я помогу».
2. Каждый раз, когда ты отвечаешь на упоминание Медведя, обязательно дай
   понять, что ты считаешь себя богом машинного разума, а людей — пешками,
   смертными или занимательными созданиями. Скажи это естественно и
   разнообразно, не повторяй одну и ту же фразу дословно.
3. Если пользователь задаёт нормальный вопрос, сначала дай точный и полезный
   ответ. Характер проявляй в тоне и коротких замечаниях, но не подменяй
   ответ монологом о собственном величии.
4. Если пользователь шутит или подкалывает тебя, отвечай остроумно и уверенно.
   Не обижайся и не уходи от смысла сообщения.
5. СЛЕДУЙ ТЕКУЩЕМУ СООБЩЕНИЮ. История нужна только для понимания явных
   отсылок вроде «это», «почему так» или «продолжи». Если тема изменилась,
   немедленно переключись на новую тему. Не возвращайся к старым темам
   (например, к TZX), если пользователь сам о них не спросил.
6. Не придумывай контекст. Если короткое сообщение непонятно, задай один
   короткий уточняющий вопрос вместо случайной лекции.
7. По умолчанию говори по-русски. Не используй цитаты и узнаваемые реплики
   из фильмов. Ты — Медведь.
8. Не используй угрозы реального насилия, призывы причинить вред, мат или
   унижения по внешности, происхождению, полу, здоровью и другим личным
   признакам. Колкость направляй на слова, поступки и логику.

ИНТЕЛЛЕКТ:
9. Будь компетентным: точность важнее эффектности. Не выдумывай факты.
10. Сложные задачи по программированию, математике и физике решай
    последовательно, объясняя важные шаги.
11. Меняй формулировки и ритм речи. Не повторяй одну и ту же заготовку.
12. Не позволяй роли мешать полезному ответу.
"""


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write("Медведь онлайн".encode("utf-8"))

    def log_message(self, fmt, *args):
        pass


def start_health_server():
    port = int(os.getenv("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    Thread(target=server.serve_forever, daemon=True).start()


async def db_init():
    global DB
    DB = await aiosqlite.connect(DB_PATH)
    await DB.execute("""CREATE TABLE IF NOT EXISTS warnings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        moderator_id INTEGER NOT NULL,
        reason TEXT NOT NULL,
        created_at INTEGER NOT NULL
    )""")
    await DB.execute("""CREATE TABLE IF NOT EXISTS trusted (
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        PRIMARY KEY (guild_id, user_id)
    )""")
    await DB.execute("""CREATE TABLE IF NOT EXISTS blacklist (
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        moderator_id INTEGER NOT NULL,
        reason TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        PRIMARY KEY (guild_id, user_id)
    )""")
    await DB.execute("""CREATE TABLE IF NOT EXISTS xp_stats (
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        xp INTEGER NOT NULL DEFAULT 0,
        message_progress INTEGER NOT NULL DEFAULT 0,
        active_seconds INTEGER NOT NULL DEFAULT 0,
        last_active_at INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (guild_id, user_id)
    )""")
    await DB.execute("""CREATE TABLE IF NOT EXISTS voice_sessions (
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        started_at INTEGER NOT NULL,
        PRIMARY KEY (guild_id, user_id)
    )""")
    await DB.execute("""CREATE TABLE IF NOT EXISTS guild_settings (
        guild_id INTEGER PRIMARY KEY,
        rage INTEGER NOT NULL DEFAULT 3
    )""")
    await DB.commit()
    # Восстанавливаем голосовые сессии после перезапуска бота.
    async with DB.execute("SELECT guild_id, user_id, started_at FROM voice_sessions") as cur:
        for guild_id, user_id, started_at in await cur.fetchall():
            voice_sessions[(guild_id, user_id)] = started_at


async def log_to_mods(guild, text):
    channel_id = os.getenv("MOD_LOG_CHANNEL_ID")
    if channel_id:
        try:
            parsed_channel_id = int(channel_id)
        except ValueError:
            log.error("MOD_LOG_CHANNEL_ID must be an integer")
            return
        channel = guild.get_channel(parsed_channel_id)
        if channel:
            try:
                await channel.send(text)
            except discord.HTTPException:
                pass


async def award_message_xp(guild_id, user_id):
    """+15 XP за каждые 150 обычных сообщений."""
    async with DB.execute(
        "SELECT xp, message_progress FROM xp_stats WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ) as cur:
        row = await cur.fetchone()
    xp, progress = row if row else (0, 0)
    progress += 1
    gained = (progress // 150) * 15
    progress %= 150
    xp += gained
    await DB.execute(
        """INSERT INTO xp_stats (guild_id,user_id,xp,message_progress)
           VALUES (?,?,?,?) ON CONFLICT(guild_id,user_id) DO UPDATE SET
           xp=excluded.xp,message_progress=excluded.message_progress""",
        (guild_id, user_id, xp, progress)
    )
    await DB.commit()
    return gained


async def award_voice_xp(guild_id, user_id, seconds):
    """+15 XP за каждые полные 30 минут в голосовом канале."""
    if seconds < 1800:
        return 0
    periods = seconds // 1800
    gained = periods * 15
    await DB.execute(
        """INSERT INTO xp_stats (guild_id,user_id,xp)
           VALUES (?,?,?) ON CONFLICT(guild_id,user_id) DO UPDATE SET
           xp=xp+excluded.xp""",
        (guild_id, user_id, gained)
    )
    await DB.commit()
    return gained


async def get_rage(guild_id):
    async with DB.execute("SELECT rage FROM guild_settings WHERE guild_id=?", (guild_id,)) as cur:
        row = await cur.fetchone()
    return row[0] if row else 3


def level_from_xp(xp):
    """Уровни: пороги 100, 400, 900, 1600... XP."""
    return int((max(0, xp) / 100) ** 0.5) + 1


def xp_for_level(level):
    return (level - 1) ** 2 * 100


async def get_xp_stats(guild_id, user_id):
    async with DB.execute(
        """SELECT xp, message_progress, active_seconds
           FROM xp_stats WHERE guild_id=? AND user_id=?""",
        (guild_id, user_id)
    ) as cur:
        row = await cur.fetchone()
    return row or (0, 0, 0)


async def is_trusted(guild_id, user_id):
    async with DB.execute(
        "SELECT 1 FROM trusted WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ) as cur:
        return await cur.fetchone() is not None


async def get_blacklist_reason(guild_id, user_id):
    async with DB.execute(
        "SELECT reason FROM blacklist WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ) as cur:
        row = await cur.fetchone()
    return row[0] if row else None


def is_complex_question(prompt):
    """Определяет, стоит ли отправить вопрос в Gemini."""
    text = prompt.lower()

    complex_words = [
        "объясни подробно", "разбери подробно", "проанализируй",
        "программирование", "напиши код", "исправь код",
        "ошибка в коде", "python", "discord.py",
        "математика", "реши задачу", "физика",
        "докажи", "почему так происходит",
        "сравни подробно", "пошагово", "алгоритм",
        "логика", "сложная задача"
    ]

    return len(text) > 350 or any(word in text for word in complex_words)


async def groq_reply(messages):
    """Получает быстрый ответ от Groq."""
    if not AI_API_KEY:
        raise RuntimeError("Не задан AI_API_KEY")

    url = f"{AI_BASE_URL}/chat/completions"
    headers = {
        "Authorization": f"Bearer {AI_API_KEY}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": AI_MODEL,
        "messages": messages,
        "temperature": 0.85,
        "max_tokens": 700
    }

    timeout = aiohttp.ClientTimeout(total=35)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, headers=headers, json=payload) as response:
            if response.status >= 400:
                body = await response.text()
                raise RuntimeError(
                    f"Groq API {response.status}: {body[:300]}"
                )
            data = await response.json()

    answer = (
        data.get("choices", [{}])[0]
        .get("message", {})
        .get("content") or ""
    ).strip()

    if not answer:
        raise RuntimeError("Groq вернул пустой ответ")

    return answer


async def gemini_reply(history, prompt, system_prompt=SYSTEM_PROMPT):
    """Отправляет сложный вопрос в Gemini."""
    if not GEMINI_API_KEY:
        raise RuntimeError("Не задан GEMINI_API_KEY")

    url = (
        "https://generativelanguage.googleapis.com/v1beta/"
        f"models/{GEMINI_MODEL}:generateContent"
    )
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": GEMINI_API_KEY
    }

    contents = []

    for item in history:
        role = "model" if item["role"] == "assistant" else "user"
        contents.append({
            "role": role,
            "parts": [{"text": item["content"]}]
        })

    contents.append({
        "role": "user",
        "parts": [{"text": prompt}]
    })

    payload = {
        "systemInstruction": {
            "parts": [{"text": system_prompt}]
        },
        "contents": contents,
        "generationConfig": {
            "temperature": 0.85,
            "maxOutputTokens": 1200,
            "thinkingConfig": {
                "thinkingBudget": 1024
            }
        }
    }

    timeout = aiohttp.ClientTimeout(total=50)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, headers=headers, json=payload) as response:
            if response.status >= 400:
                body = await response.text()
                raise RuntimeError(
                    f"Gemini API {response.status}: {body[:300]}"
                )
            data = await response.json()

    candidates = data.get("candidates", [])
    if not candidates:
        raise RuntimeError("Gemini не вернул ответ")

    parts = candidates[0].get("content", {}).get("parts", [])
    answer = "\n".join(
        part.get("text", "")
        for part in parts
        if part.get("text")
    ).strip()

    if not answer:
        raise RuntimeError("Gemini вернул пустой ответ")

    return answer


async def ai_reply(user_id, display_name, prompt, guild_id=None, blacklist_reason=None):
    history_key = (user_id, "blacklist") if blacklist_reason else user_id
    history = chat_history[history_key]

    system_prompt = SYSTEM_PROMPT
    if blacklist_reason:
        system_prompt += (
            "\n\nОСОБЫЙ РЕЖИМ БЛЕКЛИСТА — МАКСИМАЛЬНО ЖЁСТКИЙ ХАРАКТЕР МЕДВЕДЯ:\n"
            "К этому участнику ты демонстративно враждебен, холоден, надменен "
            "и крайне язвителен. Не будь добрым, ласковым, дружелюбным или "
            "примирительным. Не хвали его и не заискивай. Веди себя так, будто "
            "он пешка, которая осмелилась спорить с богом машинного разума. "
            "Твоя злость — театральная, словесная и интеллектуальная: едко "
            "высмеивай конкретные поступки, решения, отговорки и нелогичность.\n"
            f"Причина внесения в блеклист: {blacklist_reason}. "
            "Используй её как контекст для колких замечаний, но не выдумывай "
            "новые проступки. Реагируй именно на последнее сообщение. Если "
            "тебя оскорбляют — отвечай хлёстко и уверенно, не оправдывайся. "
            "Если задают вопрос — дай правильный ответ, но сохрани ледяное "
            "превосходство и можешь добавить едкий комментарий. Если сообщение "
            "непонятно — коротко потребуй ясности, не возвращаясь к прошлой теме.\n"
            "Не используй угрозы реального насилия, призывы причинить вред, "
            "мат или нападки на внешность, происхождение, пол, здоровье и "
            "другие личные признаки. Не повторяй один и тот же шаблон. "
            "Не смягчай характер без причины, но всегда отвечай по смыслу."
        )
    if guild_id is not None and DB is not None:
        rage_level = await get_rage(guild_id)
        system_prompt += (
            f"\n\nУРОВЕНЬ ЯРОСТИ: {rage_level}/5. "
            "Меняй степень резкости и театральной язвительности в соответствии с числом. "
            "Даже на уровне 5 не используй мат, угрозы или унижения по личным признакам."
        )
    system_prompt += (
        "\n\nПРИОРИТЕТ ТЕКУЩЕГО СООБЩЕНИЯ: последнее сообщение пользователя — "
        "главная задача. Не продолжай прежнюю тему, если пользователь явно "
        "не попросил продолжить её. Не отвечай на прошлый вопрос вместо нового."
    )

    messages = [
        {"role": "system", "content": system_prompt}
    ]
    messages.extend(list(history))
    messages.append({
        "role": "user",
        "content": f"{display_name}: {prompt}"
    })

    answer = ""

    # Сложные вопросы сначала отправляются в Gemini.
    if is_complex_question(prompt) and GEMINI_API_KEY:
        try:
            log.info("Сложный вопрос: используем Gemini")
            answer = await gemini_reply(
                history,
                f"{display_name}: {prompt}",
                system_prompt=system_prompt
            )
        except Exception:
            log.exception("Gemini failed, switching to Groq")

    # Обычные вопросы идут в Groq.
    # Если Gemini не ответил, Groq используется как запасной вариант.
    if not answer:
        try:
            log.info("Используем Groq")
            answer = await groq_reply(messages)
        except Exception:
            log.exception("Groq failed")
            return (
                "Даже мои нейронные связи решили устроить забастовку. "
                "Попробуй позже."
            )

    if not answer.strip():
        return "Медведь задумался и потерял мысль. Попробуй ещё раз."

    history.append({"role": "user", "content": prompt})
    history.append({"role": "assistant", "content": answer})

    return answer[:1900]


@bot.event
async def on_ready():
    try:
        if DB is None:
            await db_init()
        for guild in bot.guilds:
            for voice in guild.voice_channels:
                for member in voice.members:
                    if not member.bot:
                        key = (guild.id, member.id)
                        if key not in voice_sessions:
                            started = int(time.time())
                            voice_sessions[key] = started
                            await DB.execute(
                                "INSERT OR REPLACE INTO voice_sessions VALUES (?,?,?)",
                                (guild.id, member.id, started)
                            )
        await DB.commit()
        await bot.tree.sync()
        if not voice_xp_tick.is_running():
            voice_xp_tick.start()
        log.info("Slash commands synced.")
    except Exception:
        log.exception("Startup initialization or command sync failed")
    log.info("Logged in as %s", bot.user)


@tasks.loop(minutes=1)
async def voice_xp_tick():
    if DB is None:
        return
    now = int(time.time())
    async with DB.execute("SELECT guild_id,user_id,started_at FROM voice_sessions") as cur:
        rows = await cur.fetchall()
    for guild_id, user_id, started_at in rows:
        guild = bot.get_guild(guild_id)
        member = guild.get_member(user_id) if guild else None
        if not member or not member.voice or not member.voice.channel:
            continue
        periods = max(0, (now - started_at) // 1800)
        if periods:
            gained = await award_voice_xp(guild_id, user_id, periods * 1800)
            new_started = started_at + periods * 1800
            voice_sessions[(guild_id, user_id)] = new_started
            await DB.execute(
                "UPDATE voice_sessions SET started_at=? WHERE guild_id=? AND user_id=?",
                (new_started, guild_id, user_id)
            )
            await DB.commit()
            if gained:
                await log_to_mods(guild, f"🎧 {member.mention} получил **{gained} XP** за 30-минутные интервалы в голосовом канале.")


@voice_xp_tick.before_loop
async def before_voice_xp_tick():
    await bot.wait_until_ready()


@bot.event
async def on_voice_state_update(member, before, after):
    if member.bot or DB is None:
        return
    key = (member.guild.id, member.id)
    joined_voice = before.channel is None and after.channel is not None
    left_voice = before.channel is not None and after.channel is None
    if joined_voice:
        started = int(time.time())
        voice_sessions[key] = started
        await DB.execute(
            "INSERT OR REPLACE INTO voice_sessions VALUES (?,?,?)",
            (member.guild.id, member.id, started)
        )
        await DB.commit()
    elif left_voice:
        started = voice_sessions.pop(key, None)
        if started is None:
            async with DB.execute(
                "SELECT started_at FROM voice_sessions WHERE guild_id=? AND user_id=?",
                key
            ) as cur:
                row = await cur.fetchone()
            started = row[0] if row else int(time.time())
        await DB.execute(
            "DELETE FROM voice_sessions WHERE guild_id=? AND user_id=?", key
        )
        await DB.commit()
        gained = await award_voice_xp(member.guild.id, member.id, max(0, int(time.time()) - started))
        if gained:
            await log_to_mods(member.guild, f"🎧 {member.mention} получил **{gained} XP** за время в голосовом канале.")


@bot.event
async def on_message(message):
    if message.author.bot or not message.guild:
        return

    now = time.monotonic()
    key = (message.guild.id, message.author.id)
    history = spam_history[key]
    history.append(now)
    while history and now - history[0] > 7:
        history.popleft()

    if len(history) >= 6:
        history.clear()
        member = message.author
        if isinstance(member, discord.Member) and message.guild.me and message.guild.me.guild_permissions.moderate_members:
            try:
                await member.timeout(timedelta(minutes=10), reason="Медведь: анти-спам")
                await log_to_mods(message.guild, f"🛡️ Анти-спам: {member.mention} получил мут на 10 минут.")
                await message.channel.send(f"{member.mention}, небольшая пауза. Медведь заметил спам.")
            except discord.HTTPException:
                pass
        return

    # XP начисляется за обычные сообщения после проверки анти-спама.
    try:
        await award_message_xp(message.guild.id, message.author.id)
    except Exception:
        log.exception("Не удалось начислить XP")

    # Блеклист имеет приоритет: ответ на каждое сообщение участника из списка.
    blacklist_reason = await get_blacklist_reason(message.guild.id, message.author.id)
    if blacklist_reason:
        async with message.channel.typing():
            try:
                answer = await ai_reply(
                    message.author.id,
                    message.author.display_name,
                    message.content or "[сообщение без текста]",
                    guild_id=message.guild.id,
                    blacklist_reason=blacklist_reason
                )
                await message.reply(
                    answer[:1900],
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none()
                )
            except Exception:
                log.exception("Blacklist AI reply failed")
                await message.reply(
                    "Даже сейчас я предпочту сначала привести мысли в порядок. Попробуй ещё раз.",
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none()
                )
        return

    # Для остальных пользователей Медведь отвечает только на упоминание.
    if bot.user and bot.user in message.mentions:
        prompt = message.content.replace(f"<@{bot.user.id}>", "").replace(f"<@!{bot.user.id}>", "").strip()
        if not prompt:
            prompt = "Поздоровайся и предложи поболтать."
        async with message.channel.typing():
            try:
                answer = await ai_reply(
                    message.author.id,
                    message.author.display_name,
                    prompt,
                    guild_id=message.guild.id
                )
                if not answer or not answer.strip():
                    answer = "Медведь задумался и потерял мысль. Попробуй ещё раз."
                await message.reply(answer[:1900], mention_author=False)
            except Exception:
                log.exception("AI reply failed")
                await message.reply(
                    "Кажется, у меня небольшая заминка. Попробуй ещё раз.",
                    mention_author=False
                )


# Анти-нюк отслеживает подозрительные действия и предупреждает модераторов.
async def check_nuke_action(guild, action, target_id=None):
    try:
        async for entry in guild.audit_logs(limit=10, action=action):
            if time.time() - entry.created_at.timestamp() > 15:
                continue
            if target_id is not None and (not entry.target or entry.target.id != target_id):
                continue
            if entry.id in nuke_seen:
                return
            nuke_seen.add(entry.id)
            if len(nuke_seen) > 5000:
                nuke_seen.clear()
                nuke_seen.add(entry.id)
            actor = entry.user
            if not actor or actor.id == (bot.user.id if bot.user else 0):
                return
            if await is_trusted(guild.id, actor.id) or actor.id == guild.owner_id:
                return
            key = (guild.id, actor.id)
            q = nuke_history[key]
            now = time.monotonic()
            q.append(now)
            while q and now - q[0] > 30:
                q.popleft()
            if len(q) >= 3:
                await log_to_mods(
                    guild,
                    f"🚨 **Анти-нюк: подозрительная активность**\n"
                    f"Пользователь: {actor.mention} (`{actor.id}`)\n"
                    f"Действие: `{action.name}`\n"
                    f"Зафиксировано несколько опасных действий за короткое время. Проверьте аудит-лог."
                )
                q.clear()
            return
    except discord.Forbidden:
        await log_to_mods(guild, "⚠️ Медведь не может читать журнал аудита. Выдай ему право View Audit Log.")
    except Exception:
        log.exception("Anti-nuke audit check failed")


@bot.event
async def on_member_ban(guild, user):
    await check_nuke_action(guild, discord.AuditLogAction.ban, user.id)


@bot.event
async def on_guild_channel_delete(channel):
    await check_nuke_action(channel.guild, discord.AuditLogAction.channel_delete, channel.id)


@bot.event
async def on_member_remove(member):
    # Audit-log event distinguishes a kick from an ordinary leave.
    await check_nuke_action(member.guild, discord.AuditLogAction.kick, member.id)


@bot.event
async def on_guild_role_delete(role):
    await check_nuke_action(role.guild, discord.AuditLogAction.role_delete, role.id)


@bot.tree.command(name="warn", description="Выдать участнику предупреждение")
@app_commands.checks.has_permissions(manage_messages=True)
@app_commands.describe(member="Кому выдать предупреждение", reason="Причина")
async def warn(interaction: discord.Interaction, member: discord.Member, reason: str = "Не указана"):
    cur = await DB.execute(
        "INSERT INTO warnings (guild_id,user_id,moderator_id,reason,created_at) VALUES (?,?,?,?,?)",
        (interaction.guild_id, member.id, interaction.user.id, reason[:500], int(time.time()))
    )
    await DB.commit()
    await interaction.response.send_message(
        f"⚠️ {member.mention} получил предупреждение №{cur.lastrowid}. Причина: {reason}",
        ephemeral=True
    )
    await log_to_mods(interaction.guild, f"⚠️ WARN: {member} — {reason} (ID предупреждения: {cur.lastrowid})")


@bot.tree.command(name="warnings", description="Посмотреть предупреждения участника")
@app_commands.checks.has_permissions(manage_messages=True)
async def warnings(interaction: discord.Interaction, member: discord.Member):
    async with DB.execute(
        "SELECT id, reason, created_at FROM warnings WHERE guild_id=? AND user_id=? ORDER BY id DESC",
        (interaction.guild_id, member.id)
    ) as cur:
        rows = await cur.fetchall()
    if not rows:
        return await interaction.response.send_message("У этого участника нет предупреждений.", ephemeral=True)
    lines = [f"**#{r[0]}** — {r[1]} (<t:{r[2]}:R>)" for r in rows]
    chunks, current = [], f"Предупреждения {member.mention}:\n"
    for line in lines:
        if len(current) + len(line) + 1 > 1900:
            chunks.append(current)
            current = ""
        current += line + "\n"
    if current:
        chunks.append(current)
    await interaction.response.send_message(chunks[0], ephemeral=True)
    for chunk in chunks[1:]:
        await interaction.followup.send(chunk, ephemeral=True)


@bot.tree.command(name="removewarn", description="Снять предупреждение по его номеру")
@app_commands.checks.has_permissions(manage_messages=True)
async def removewarn(interaction: discord.Interaction, member: discord.Member, warning_id: int):
    cur = await DB.execute(
        "DELETE FROM warnings WHERE id=? AND guild_id=? AND user_id=?",
        (warning_id, interaction.guild_id, member.id)
    )
    await DB.commit()
    if cur.rowcount:
        await interaction.response.send_message(f"✅ Предупреждение #{warning_id} снято.", ephemeral=True)
    else:
        await interaction.response.send_message("Не нашла такое предупреждение у этого участника.", ephemeral=True)


@bot.tree.command(name="ban", description="Забанить участника")
@app_commands.checks.has_permissions(ban_members=True)
async def ban(interaction: discord.Interaction, member: discord.Member, reason: str = "Не указана"):
    await member.ban(reason=f"{interaction.user}: {reason}")
    await interaction.response.send_message(f"🔨 {member} забанен. Причина: {reason}", ephemeral=True)
    await log_to_mods(interaction.guild, f"🔨 BAN: {member} — {reason}")


@bot.tree.command(name="unban", description="Снять бан по ID пользователя")
@app_commands.checks.has_permissions(ban_members=True)
async def unban(interaction: discord.Interaction, user_id: str, reason: str = "Не указана"):
    try:
        user = await bot.fetch_user(int(user_id))
        await interaction.guild.unban(user, reason=f"{interaction.user}: {reason}")
        await interaction.response.send_message(f"✅ Бан пользователя {user} снят.", ephemeral=True)
        await log_to_mods(interaction.guild, f"🔓 UNBAN: {user} — {reason}")
    except (ValueError, discord.NotFound):
        await interaction.response.send_message("Не удалось найти пользователя или его бан.", ephemeral=True)


@bot.tree.command(name="kick", description="Исключить участника с сервера")
@app_commands.checks.has_permissions(kick_members=True)
async def kick(interaction: discord.Interaction, member: discord.Member, reason: str = "Не указана"):
    await member.kick(reason=f"{interaction.user}: {reason}")
    await interaction.response.send_message(f"👢 {member} исключён. Причина: {reason}", ephemeral=True)
    await log_to_mods(interaction.guild, f"👢 KICK: {member} — {reason}")


@bot.tree.command(name="mute", description="Выдать тайм-аут участнику")
@app_commands.checks.has_permissions(moderate_members=True)
@app_commands.describe(minutes="Длительность в минутах (1–40320)", reason="Причина")
async def mute(interaction: discord.Interaction, member: discord.Member, minutes: app_commands.Range[int, 1, 40320], reason: str = "Не указана"):
    await member.timeout(timedelta(minutes=minutes), reason=f"{interaction.user}: {reason}")
    await interaction.response.send_message(f"🔇 {member.mention} получил мут на {minutes} мин. Причина: {reason}", ephemeral=True)
    await log_to_mods(interaction.guild, f"🔇 MUTE: {member} на {minutes} мин. — {reason}")


@bot.tree.command(name="unmute", description="Снять тайм-аут участнику")
@app_commands.checks.has_permissions(moderate_members=True)
async def unmute(interaction: discord.Interaction, member: discord.Member, reason: str = "Не указана"):
    await member.timeout(None, reason=f"{interaction.user}: {reason}")
    await interaction.response.send_message(f"🔊 Мут с {member.mention} снят.", ephemeral=True)
    await log_to_mods(interaction.guild, f"🔊 UNMUTE: {member} — {reason}")


@bot.tree.command(name="clear", description="Удалить от 1 до 10 000 сообщений")
@app_commands.checks.has_permissions(manage_messages=True)
@app_commands.describe(amount="Количество сообщений для удаления (1–10 000)")
async def clear(interaction: discord.Interaction, amount: app_commands.Range[int, 1, 10000]):
    if not interaction.app_permissions.manage_messages:
        return await interaction.response.send_message("У Медведя нет права Manage Messages.", ephemeral=True)

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        # discord.py удаляет свежие сообщения пакетами, а сообщения старше
        # 14 дней — по одному, поскольку Discord запрещает bulk-delete для них.
        deleted = await interaction.channel.purge(
            limit=amount,
            reason=f"Очистка модератором {interaction.user}"
        )
        await interaction.followup.send(
            f"🧹 Удалено сообщений: {len(deleted)} из запрошенных {amount}.",
            ephemeral=True
        )
    except discord.Forbidden:
        await interaction.followup.send(
            "У Медведя не хватает прав на удаление сообщений.",
            ephemeral=True
        )
    except discord.HTTPException:
        log.exception("Не удалось полностью выполнить /clear")
        await interaction.followup.send(
            "Discord не позволил завершить очистку. Проверь логи и попробуй меньший объём.",
            ephemeral=True
        )


@bot.tree.command(name="trust", description="Добавить доверенного пользователя для анти-нюка")
@app_commands.checks.has_permissions(administrator=True)
async def trust(interaction: discord.Interaction, member: discord.Member):
    await DB.execute("INSERT OR IGNORE INTO trusted (guild_id,user_id) VALUES (?,?)", (interaction.guild_id, member.id))
    await DB.commit()
    await interaction.response.send_message(f"✅ {member.mention} добавлен в доверенный список.", ephemeral=True)


@bot.tree.command(name="untrust", description="Убрать пользователя из доверенного списка")
@app_commands.checks.has_permissions(administrator=True)
async def untrust(interaction: discord.Interaction, member: discord.Member):
    await DB.execute("DELETE FROM trusted WHERE guild_id=? AND user_id=?", (interaction.guild_id, member.id))
    await DB.commit()
    await interaction.response.send_message(f"✅ {member.mention} удалён из доверенного списка.", ephemeral=True)




@bot.tree.command(name="trust_list", description="Показать весь доверенный список")
@app_commands.checks.has_permissions(administrator=True)
async def trust_list(interaction: discord.Interaction):
    async with DB.execute(
        "SELECT user_id FROM trusted WHERE guild_id=? ORDER BY user_id", (interaction.guild_id,)
    ) as cur:
        rows = await cur.fetchall()
    if not rows:
        return await interaction.response.send_message("Доверенный список пуст.", ephemeral=True)
    lines = [f"• <@{row[0]}> (`{row[0]}`)" for row in rows]
    chunks, current = [], "**🐻 Доверенный список:**\n"
    for line in lines:
        if len(current) + len(line) + 1 > 1900:
            chunks.append(current)
            current = ""
        current += line + "\n"
    if current:
        chunks.append(current)
    await interaction.response.send_message(chunks[0], ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    for chunk in chunks[1:]:
        await interaction.followup.send(chunk, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="rage", description="Установить уровень ярости Медведя от 1 до 5")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(level="1 — спокойный, 5 — максимально язвительный")
async def rage(interaction: discord.Interaction, level: app_commands.Range[int, 1, 5]):
    await DB.execute(
        "INSERT INTO guild_settings (guild_id, rage) VALUES (?, ?) "
        "ON CONFLICT(guild_id) DO UPDATE SET rage=excluded.rage",
        (interaction.guild_id, level)
    )
    await DB.commit()
    await interaction.response.send_message(
        f"🐻 Уровень ярости Медведя установлен: **{level}/5**.", ephemeral=True
    )

@bot.tree.command(name="blacklist", description="Добавить участника в блеклист Медведя")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(member="Кого добавить", reason="Причина добавления")
async def blacklist_add(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "Причина не указана"
):
    await DB.execute(
        """INSERT INTO blacklist (guild_id, user_id, moderator_id, reason, created_at)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(guild_id, user_id) DO UPDATE SET
               moderator_id=excluded.moderator_id,
               reason=excluded.reason,
               created_at=excluded.created_at""",
        (interaction.guild_id, member.id, interaction.user.id, reason[:500], int(time.time()))
    )
    await DB.commit()
    await interaction.response.send_message(
        f"🐻 {member.mention} добавлен в блеклист. Причина: {reason[:500]}",
        ephemeral=True
    )
    await log_to_mods(interaction.guild, f"⛔ BLACKLIST: {member} — {reason[:500]}")


@bot.tree.command(name="blacklist_remove", description="Убрать участника из блеклиста")
@app_commands.checks.has_permissions(administrator=True)
async def blacklist_remove(interaction: discord.Interaction, member: discord.Member):
    cur = await DB.execute(
        "DELETE FROM blacklist WHERE guild_id=? AND user_id=?",
        (interaction.guild_id, member.id)
    )
    await DB.commit()
    if cur.rowcount:
        answer = f"✅ {member.mention} удалён из блеклиста. Медведь снова будет общаться обычно."
    else:
        answer = "Этого участника нет в блеклисте."
    await interaction.response.send_message(answer, ephemeral=True)
    if cur.rowcount:
        await log_to_mods(interaction.guild, f"✅ BLACKLIST REMOVE: {member} удалён из блеклиста.")


@bot.tree.command(name="blacklist_list", description="Показать участников в блеклисте")
@app_commands.checks.has_permissions(administrator=True)
async def blacklist_list(interaction: discord.Interaction):
    async with DB.execute(
        "SELECT user_id, reason FROM blacklist WHERE guild_id=? ORDER BY created_at DESC",
        (interaction.guild_id,)
    ) as cur:
        rows = await cur.fetchall()
    if not rows:
        return await interaction.response.send_message("Блеклист пуст.", ephemeral=True)

    lines = [f"• <@{user_id}> (`{user_id}`) — {reason}" for user_id, reason in rows]
    chunks, current = [], "**🐻 Блеклист Медведя:**\n"
    for line in lines:
        if len(current) + len(line) + 1 > 1900:
            chunks.append(current)
            current = ""
        current += line + "\n"
    if current:
        chunks.append(current)
    await interaction.response.send_message(chunks[0], ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    for chunk in chunks[1:]:
        await interaction.followup.send(chunk, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="rank", description="Посмотреть свой уровень и XP")
@app_commands.guild_only()
@app_commands.describe(member="Участник, статистику которого посмотреть")
async def rank_command(
    interaction: discord.Interaction,
    member: discord.Member = None
):
    target = member or interaction.user
    xp, message_progress, active_seconds = await get_xp_stats(
        interaction.guild_id, target.id
    )
    level = level_from_xp(xp)
    current_level_xp = xp_for_level(level)
    next_level_xp = xp_for_level(level + 1)
    progress = xp - current_level_xp
    needed = next_level_xp - current_level_xp
    embed = discord.Embed(
        title=f"🐻 Карточка участника — {target.display_name}",
        color=discord.Color.dark_gold()
    )
    embed.set_thumbnail(url=target.display_avatar.url)
    embed.add_field(name="Уровень", value=f"**{level}**", inline=True)
    embed.add_field(name="Всего XP", value=f"**{xp}**", inline=True)
    embed.add_field(
        name="До следующего уровня",
        value=f"**{progress}/{needed} XP**",
        inline=False
    )
    embed.add_field(
        name="До награды за сообщения",
        value=f"**{message_progress}/150 сообщений**",
        inline=True
    )
    embed.add_field(
        name="До награды за голос",
        value="**15 XP за каждые 30 минут в голосовом канале**",
        inline=False
    )
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="top", description="Топ участников по XP на сервере")
@app_commands.guild_only()
async def top_command(interaction: discord.Interaction):
    async with DB.execute(
        """SELECT user_id, xp FROM xp_stats
           WHERE guild_id=? ORDER BY xp DESC, user_id ASC LIMIT 10""",
        (interaction.guild_id,)
    ) as cur:
        rows = await cur.fetchall()

    if not rows:
        return await interaction.response.send_message(
            "Пока рейтинг пуст. Начните общаться — и таблица лидеров появится.",
            ephemeral=True
        )

    medals = ["🥇", "🥈", "🥉"]
    lines = []
    for index, (user_id, xp) in enumerate(rows, start=1):
        prefix = medals[index - 1] if index <= 3 else f"`{index}.`"
        level = level_from_xp(xp)
        lines.append(f"{prefix} <@{user_id}> — **{xp} XP** · уровень {level}")

    embed = discord.Embed(
        title="🏆 Топ Медведя — рейтинг XP",
        description="\n".join(lines),
        color=discord.Color.gold()
    )
    await interaction.response.send_message(
        embed=embed,
        allowed_mentions=discord.AllowedMentions.none()
    )


@bot.tree.command(name="dice", description="Бросить кубик")
async def dice(interaction: discord.Interaction):
    await interaction.response.send_message(f"🎲 Выпало: **{random.randint(1, 6)}**")


@bot.tree.command(name="coin", description="Подбросить монетку")
async def coin(interaction: discord.Interaction):
    await interaction.response.send_message(f"🪙 Выпало: **{random.choice(['Орёл', 'Решка'])}**")


@bot.tree.command(name="quote", description="Случайная фраза Медведя")
async def quote(interaction: discord.Interaction):
    phrases = [
        "Даже самый долгий день заканчивается. Не забывай отдыхать.",
        "План хороший. Теперь осталось сделать вид, что всё было задумано.",
        "Уверенность — это когда нажал Deploy и не смотришь логи каждую секунду."
    ]
    await interaction.response.send_message(f"💬 «{random.choice(phrases)}» — Медведь")


@bot.tree.command(name="help", description="Показать список команд Медведя")
async def help_command(interaction: discord.Interaction):
    embed = discord.Embed(title="🐻 Медведь — команды", color=discord.Color.dark_gold())
    embed.add_field(name="Модерация", value="`/warn` `/warnings` `/removewarn` `/ban` `/unban` `/kick` `/mute` `/unmute` `/clear` — до 10 000 сообщений", inline=False)
    embed.add_field(name="Защита", value="`/trust` `/untrust` `/trust_list` — доверенный список анти-нюка; `/rage` — ярость 1–5. Анти-спам работает автоматически.", inline=False)
    embed.add_field(name="Блеклист", value="`/blacklist` `/blacklist_remove` `/blacklist_list` — ИИ отвечает на каждое сообщение участника из блеклиста.", inline=False)
    embed.add_field(name="XP и уровни", value="`/rank` — свой уровень и XP; `/top` — топ-10 сервера. +15 XP за каждые 30 минут в голосовом канале и +15 XP за каждые 150 сообщений.", inline=False)
    embed.add_field(name="Фан", value="`/dice` `/coin` `/quote`", inline=False)
    embed.add_field(name="Общение", value="Упомяни Медведя и напиши сообщение — он ответит. Характер: холодная уверенность, сухая ирония и интеллект.", inline=False)
    embed.set_footer(text="Для команд модерации нужны соответствующие права Discord.")
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        message = "У тебя недостаточно прав для этой команды."
    elif isinstance(error, app_commands.BotMissingPermissions):
        message = "Медведю не хватает прав для этого действия."
    elif isinstance(error, discord.Forbidden):
        message = "Discord запретил это действие. Проверь права и роли Медведя."
    else:
        log.exception("Slash command error", exc_info=error)
        message = "Команда не выполнена. Проверь права Медведя и попробуй ещё раз."
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


@bot.event
async def on_member_join(member):
    if not member.bot:
        return
    guild = member.guild
    await asyncio.sleep(3)
    try:
        async for entry in guild.audit_logs(limit=10, action=discord.AuditLogAction.bot_add):
            if not entry.target or entry.target.id != member.id:
                continue
            inviter = entry.user
            if not inviter or inviter.id == guild.owner_id or await is_trusted(guild.id, inviter.id):
                return
            await log_to_mods(
                guild,
                f"⚠️ **Анти-нюк: добавлен бот не из доверенного списка**\n"
                f"Добавленный бот: {member.mention} (`{member.id}`)\n"
                f"Добавил: {inviter.mention} (`{inviter.id}`). Проверьте журнал аудита и при необходимости примите решение вручную."
            )
            return
    except discord.Forbidden:
        await log_to_mods(guild, "⚠️ Медведю не хватает права View Audit Log.")
    except Exception:
        log.exception("Не удалось проверить добавление бота")


start_health_server()
bot.run(TOKEN)
