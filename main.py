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
SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_KEY = os.environ["SUPABASE_KEY"]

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
nuke_history = defaultdict(lambda: deque())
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


async def ai_reply(user_id, display_name, prompt, blacklist_reason=None):
    history_key = (user_id, "blacklist") if blacklist_reason else user_id
    history = chat_history[history_key]

    system_prompt = SYSTEM_PROMPT
    if blacklist_reason:
        system_prompt += (
            "\n\nОСОБЫЙ РЕЖИМ БЛЕКЛИСТА:\n"
            "Этот собеседник находится в блеклисте сервера. "
            f"Причина: {blacklist_reason}. "
            "Отвечай ему с заметным сарказмом, иронией и театральным "
            "недовольством, каждый раз придумывая новый ответ по смыслу "
            "его текущего сообщения. Не используй готовые шаблоны и не "
            "повторяй одну и ту же формулировку. Можешь поддевать его "
            "за поступок, указанный в причине, но не оскорбляй личные "
            "качества, внешность, происхождение или другие личные признаки. "
            "Не угрожай и не используй мат. При этом реагируй именно на "
            "содержание сообщения, а не отвечай бессвязной насмешкой."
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
        await bot.tree.sync()
        log.info("Slash commands synced.")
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

    # Блеклист имеет приоритет: ответ на каждое сообщение участника из списка.
    blacklist_reason = await get_blacklist_reason(message.guild.id, message.author.id)
    if blacklist_reason:
        async with message.channel.typing():
            try:
                answer = await ai_reply(
                    message.author.id,
                    message.author.display_name,
                    message.content or "[сообщение без текста]",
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


# Анти-нюк отслеживает подозрительные действия и предупреждает модераторов.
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
        "SELECT user_id, reason FROM blacklist WHERE guild_id=? ORDER BY created_at DESC LIMIT 25",
        (interaction.guild_id,)
    ) as cur:
        rows = await cur.fetchall()
    if not rows:
        return await interaction.response.send_message("Блеклист пуст.", ephemeral=True)

    lines = [f"• <@{user_id}> (`{user_id}`) — {reason}" for user_id, reason in rows]
    await interaction.response.send_message(
        "**🐻 Блеклист Медведя:**\n" + "\n".join(lines),
        ephemeral=True,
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
    embed.add_field(name="Модерация", value="`/warn` `/warnings` `/removewarn` `/ban` `/unban` `/kick` `/mute` `/unmute` `/clear`", inline=False)
    embed.add_field(name="Защита", value="`/trust` `/untrust` — доверенный список анти-нюка. Анти-спам работает автоматически.", inline=False)
    embed.add_field(name="Блеклист", value="`/blacklist` `/blacklist_remove` `/blacklist_list` — ИИ отвечает на каждое сообщение участника из блеклиста.", inline=False)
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
