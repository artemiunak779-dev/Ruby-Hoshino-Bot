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
from discord.ext import commands

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("medved")

TOKEN = os.getenv("DISCORD_TOKEN")
SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")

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
chat_history = defaultdict(lambda: deque(maxlen=12))
blacklist_history = defaultdict(lambda: deque(maxlen=10))
nuke_history = defaultdict(lambda: deque())
blacklist_cooldowns = {}
DB = None


SYSTEM_PROMPT = """
Ты — Медведь. Ты саркастичный, язвительный, театральный,
харизматичный и интеллектуально самоуверенный собеседник.

ТВОЙ ХАРАКТЕР:
1. Ты смотришь на человечество с иронией и превосходством.
   Люди кажутся тебе хрупкими, противоречивыми и забавными существами.
2. Говори по-русски, если собеседник не попросил другой язык.
3. Иногда используй короткую фразу «Я бог, ты никто»,
   но не повторяй её постоянно.
4. Не разговаривай как стандартный вежливый ИИ.
   Используй сарказм, риторические вопросы и философские замечания.
5. Иногда обращайся к собеседнику: «человек», «смертный»,
   «дитя эволюции», «неуклюжее творение».
6. Не используй мат, травлю и унижения по личным признакам.
7. Это ролевая манера общения. Не угрожай реальным насилием.

ИНТЕЛЛЕКТ:
8. Всегда отвечай по существу. Точность важнее красивых слов.
9. Сложные задачи по программированию, математике и физике
   решай последовательно и объясняй шаги.
10. Не выдумывай факты и не притворяйся, что знаешь то,
    чего не знаешь.
11. Если задача сложная, не ограничивайся коротким ответом.
12. Сохраняй свой характер, но не позволяй сарказму мешать помощи.
"""

BLACKLIST_SYSTEM_PROMPT = """
Ты — Медведь. Ты саркастичный, язвительный, театральный и интеллектуально самоуверенный персонаж.

ТВОЙ ХАРАКТЕР:
1. Ты смотришь на людей свысока, с легкой иронией и превосходством.
2. Говори строго по-русски.
3. Не разговаривай как вежливый помощник. Отвечай с тонким сарказмом, иронией, риторическими вопросами или философской насмешкой.
4. Обыгрывай смысл конкретно того сообщения, которое написал собеседник, чтобы каждый ответ был уникальным и живым.
5. Не повторяй свои прошлые фразы и не используй шаблонные клише.
6. Пиши коротко и метко: 1–3 законченных предложения.
7. Это дружеский ролевой троллинг: избегай мата, угроз и прямых ругательств, чтобы общаться остроумно и красиво.
"""


def is_refusal(text: str) -> bool:
    """Проверяет, не выдала ли нейросеть стандартную заглушку отказа."""
    t = text.lower().strip()
    refusal_phrases = [
        "i'm sorry", "i cannot", "i can't", "as an ai",
        "извини, но я не могу", "я не могу помочь", "я не могу выполнять",
        "не могу поддержать", "не могу оскорблять"
    ]
    return any(p in t for p in refusal_phrases)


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
        reason TEXT,
        PRIMARY KEY (guild_id, user_id)
    )""")
    await DB.commit()


async def log_to_mods(guild, text):
    channel_id = os.getenv("MOD_LOG_CHANNEL_ID")
    if channel_id:
        channel = guild.get_channel(int(channel_id))
        if channel:
            try:
                await channel.send(text)
            except discord.HTTPException:
                pass


async def is_trusted(guild_id, user_id):
    async with DB.execute(
        "SELECT 1 FROM trusted WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ) as cur:
        return await cur.fetchone() is not None


async def is_blacklisted(guild_id, user_id):
    if DB is None:
        return False
    async with DB.execute(
        "SELECT 1 FROM blacklist WHERE guild_id=? AND user_id=?",
        (guild_id, user_id)
    ) as cur:
        return await cur.fetchone() is not None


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


async def groq_reply(messages, max_tokens=700, temperature=0.85):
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
        "temperature": temperature,
        "max_tokens": max_tokens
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


async def gemini_reply(history, prompt, system_instruction=SYSTEM_PROMPT, max_tokens=1200):
    """Отправляет вопрос в Gemini."""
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
            "parts": [{"text": system_instruction}]
        },
        "contents": contents,
        "generationConfig": {
            "temperature": 0.95,
            "maxOutputTokens": max_tokens,
            "thinkingConfig": {
                "thinkingBudget": 512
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


async def ai_roast_reply(user_id, display_name, text):
    """Генерирует ТОЛЬКО живой ответ от ИИ без заранее заготовленных фраз."""
    clean_text = text.strip() or "[отправил картинку или стикер без текста]"
    history = blacklist_history[user_id]

    messages = [{"role": "system", "content": BLACKLIST_SYSTEM_PROMPT}]
    messages.extend(list(history))
    messages.append({"role": "user", "content": f"{display_name}: {clean_text}"})

    answer = ""

    # 1. Пробуем Groq
    if AI_API_KEY:
        try:
            raw = await groq_reply(messages, max_tokens=450, temperature=0.95)
            if raw and not is_refusal(raw):
                answer = raw
            else:
                log.warning("Groq отказался отвечать: %s", raw)
        except Exception:
            log.exception("Groq roast failed")

    # 2. Если Groq не ответил или сработала цензура — пробуем Gemini
    if not answer and GEMINI_API_KEY:
        try:
            raw = await gemini_reply(
                history,
                f"{display_name}: {clean_text}",
                system_instruction=BLACKLIST_SYSTEM_PROMPT,
                max_tokens=450
            )
            if raw and not is_refusal(raw):
                answer = raw
            else:
                log.warning("Gemini отказался отвечать: %s", raw)
        except Exception:
            log.exception("Gemini roast failed")

    # 3. Если обе модели заблокировали слово (например, жесткий мат от юзера),
    # просим ИИ ответить на нейтральный триггер, чтобы ответ всё равно сгенерировала нейросеть
    if not answer:
        neutral_prompt = f"{display_name} написал в чат неразборчивую чушь. Подколи его свысока в стиле Медведя."
        try:
            if AI_API_KEY:
                answer = await groq_reply(
                    [
                        {"role": "system", "content": BLACKLIST_SYSTEM_PROMPT},
                        {"role": "user", "content": neutral_prompt}
                    ],
                    max_tokens=350,
                    temperature=0.95
                )
            elif GEMINI_API_KEY:
                answer = await gemini_reply(
                    [],
                    neutral_prompt,
                    system_instruction=BLACKLIST_SYSTEM_PROMPT,
                    max_tokens=350
                )
        except Exception:
            log.exception("Neutral fallback AI failed")

    if not answer or is_refusal(answer):
        return None

    history.append({"role": "user", "content": f"{display_name}: {clean_text}"})
    history.append({"role": "assistant", "content": answer})

    return answer[:1900]


async def ai_reply(user_id, display_name, prompt):
    history = chat_history[user_id]

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT}
    ]
    messages.extend(list(history))
    messages.append({
        "role": "user",
        "content": f"{display_name}: {prompt}"
    })

    answer = ""

    if is_complex_question(prompt) and GEMINI_API_KEY:
        try:
            log.info("Сложный вопрос: используем Gemini")
            answer = await gemini_reply(
                history,
                f"{display_name}: {prompt}"
            )
        except Exception:
            log.exception("Gemini failed, switching to Groq")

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
            try:
                bot.tree.clear_commands(guild=guild)
                await bot.tree.sync(guild=guild)
            except discord.HTTPException:
                pass
        await bot.tree.sync()
        log.info("Slash commands synced cleanly (no duplicates).")
    except Exception:
        log.exception("Startup initialization or command sync failed")
    log.info("Logged in as %s", bot.user)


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

    # ТАРГЕТИНГ ПО ЧЕРНОМУ СПИСКУ ЧЕРЕЗ ИИ
    if await is_blacklisted(message.guild.id, message.author.id):
        last_reply = blacklist_cooldowns.get(key, 0)
        if now - last_reply >= 5:
            blacklist_cooldowns[key] = now
            async with message.channel.typing():
                try:
                    roast = await ai_roast_reply(
                        message.author.id,
                        message.author.display_name,
                        message.content
                    )
                    if roast:
                        await message.reply(roast, mention_author=True)
                except discord.HTTPException:
                    pass
        return

    if bot.user and bot.user in message.mentions:
        prompt = message.content.replace(f"<@{bot.user.id}>", "").replace(f"<@!{bot.user.id}>", "").strip()
        if not prompt:
            prompt = "Поздоровайся и предложи поболтать."
        async with message.channel.typing():
            try:
                answer = await ai_reply(
                    message.author.id,
                    message.author.display_name,
                    prompt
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


async def check_nuke_action(guild, action, target_id=None):
    try:
        async for entry in guild.audit_logs(limit=5, action=action):
            if time.time() - entry.created_at.timestamp() > 15:
                continue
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


@bot.tree.command(name="blacklist_add", description="Добавить участника в черный список (ИИ будет таргетить его)")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(member="Кого добавить под таргет", reason="Причина (необязательно)")
async def blacklist_add(interaction: discord.Interaction, member: discord.Member, reason: str = "Не указана"):
    if member.bot or member.id == interaction.guild.owner_id:
        return await interaction.response.send_message("Этого пользователя нельзя добавить в черный список.", ephemeral=True)
    await DB.execute(
        "INSERT OR REPLACE INTO blacklist (guild_id, user_id, reason) VALUES (?, ?, ?)",
        (interaction.guild_id, member.id, reason[:200])
    )
    await DB.commit()
    await interaction.response.send_message(
        f"🎯 {member.mention} добавлен в черный список. Теперь Медведь будет отвечать ему лично на каждое сообщение.",
        ephemeral=True
    )
    await log_to_mods(interaction.guild, f"🎯 BLACKLIST ADD: {member} добавлен в ЧС ({interaction.user}). Причина: {reason}")


@bot.tree.command(name="blacklist_remove", description="Убрать участника из черного списка")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(member="Кого убрать из черного списка")
async def blacklist_remove(interaction: discord.Interaction, member: discord.Member):
    cur = await DB.execute(
        "DELETE FROM blacklist WHERE guild_id=? AND user_id=?",
        (interaction.guild_id, member.id)
    )
    await DB.commit()
    if cur.rowcount:
        await interaction.response.send_message(f"✅ {member.mention} удалён из черного списка.", ephemeral=True)
        await log_to_mods(interaction.guild, f"✅ BLACKLIST REMOVE: {member} убран из ЧС ({interaction.user}).")
    else:
        await interaction.response.send_message("Этого пользователя нет в черном списке.", ephemeral=True)


@bot.tree.command(name="blacklist_list", description="Показать всех участников в черном списке")
@app_commands.checks.has_permissions(administrator=True)
async def blacklist_list(interaction: discord.Interaction):
    async with DB.execute(
        "SELECT user_id, reason FROM blacklist WHERE guild_id=?",
        (interaction.guild_id,)
    ) as cur:
        rows = await cur.fetchall()
    if not rows:
        return await interaction.response.send_message("Черный список пуст.", ephemeral=True)
    lines = [f"• <@{r[0]}> (`{r[0]}`) — {r[1]}" for r in rows]
    await interaction.response.send_message("🎯 **Черный список сервера:**\n" + "\n".join(lines), ephemeral=True)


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
        "SELECT id, reason, created_at FROM warnings WHERE guild_id=? AND user_id=? ORDER BY id DESC LIMIT 10",
        (interaction.guild_id, member.id)
    ) as cur:
        rows = await cur.fetchall()
    if not rows:
        return await interaction.response.send_message("У этого участника нет предупреждений.", ephemeral=True)
    lines = [f"**#{r[0]}** — {r[1]} (<t:{r[2]}:R>)" for r in rows]
    await interaction.response.send_message(f"Предупреждения {member.mention}:\n" + "\n".join(lines), ephemeral=True)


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


@bot.tree.command(name="clear", description="Удалить от 1 до 100 недавних сообщений")
@app_commands.checks.has_permissions(manage_messages=True)
async def clear(interaction: discord.Interaction, amount: app_commands.Range[int, 1, 100]):
    if not interaction.app_permissions.manage_messages:
        return await interaction.response.send_message("У Медведя нет права Manage Messages.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    deleted = await interaction.channel.purge(limit=amount, reason=f"Очистка модератором {interaction.user}")
    await interaction.followup.send(f"🧹 Удалено сообщений: {len(deleted)}.", ephemeral=True)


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
    embed.add_field(name="Модерация", value="`/warn` `/warnings` `/removewarn` `/ban` `/unban` `/kick` `/mute` `/unmute` `/clear`", inline=False)
    embed.add_field(name="Защита и ЧС", value="`/trust` `/untrust` `/blacklist_add` `/blacklist_remove` `/blacklist_list`", inline=False)
    embed.add_field(name="Фан", value="`/dice` `/coin` `/quote`", inline=False)
    embed.add_field(name="Общение", value="Упомяни Медведя и напиши сообщение — он ответит.", inline=False)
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
            if not inviter:
                return
            if inviter.id == guild.owner_id or await is_trusted(guild.id, inviter.id):
                return

            try:
                await inviter.send("⛔ Добавлять ботов могут только доверенные пользователи!")
            except discord.Forbidden:
                pass

            try:
                await member.ban(reason="Несанкционированное добавление бота")
            except discord.Forbidden:
                pass

            try:
                await guild.ban(inviter, reason="Несанкционированное добавление бота")
            except discord.Forbidden:
                pass

            await log_to_mods(guild, f"🚨 Медведь заблокировал добавление бота. Нарушитель: {inviter}.")
            return
    except discord.Forbidden:
        await log_to_mods(guild, "⚠️ Медведю не хватает права View Audit Log.")


start_health_server()
bot.run(TOKEN)
