import os
import time
import random
from collections import defaultdict, deque
from datetime import timedelta
import discord
from discord import app_commands
from discord.ext import commands
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

# Ruby Hoshino Bot
# Put DISCORD_TOKEN in Replit Secrets. Never paste the token into this file.
# Optional: TRUSTED_USER_IDS = comma-separated Discord user IDs.

TOKEN = os.getenv("DISCORD_TOKEN")
TRUSTED_IDS = {
    int(x.strip()) for x in os.getenv("TRUSTED_USER_IDS", "").split(",")
    if x.strip().isdigit()
}

if not TOKEN:
    raise RuntimeError("Add DISCORD_TOKEN to Replit Secrets before starting the bot.")

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.guilds = True

bot = commands.Bot(command_prefix="!", intents=intents)

# Anti-spam: 6 messages in 7 seconds -> timeout for 10 minutes.
SPAM_WINDOW_SECONDS = 7
SPAM_MESSAGE_LIMIT = 6
SPAM_TIMEOUT = timedelta(minutes=10)
spam_messages = defaultdict(deque)
spam_muted_until = {}

# Anti-nuke: watch destructive moderation/server-structure actions.
# 3 watched actions by the same non-trusted member in 30 seconds -> alert
# moderators and attempt a 10-minute timeout. This is a detection layer,
# not a guarantee against a server owner or an administrator with higher powers.
NUKE_WINDOW_SECONDS = 30
NUKE_ACTION_LIMIT = 3
NUKE_TIMEOUT = timedelta(minutes=10)
nuke_actions = defaultdict(deque)

SASSY_REPLIES = [
    "Ой, аргументы закончились? 😌",
    "Эй, полегче! Я тут помогаю, а не участвую в конкурсе грубости. 💗",
    "Храбрость — это хорошо, а хорошие какашки ещё лучше. ⭐",
    "Не впечатляет дауна кусок. Попробуй общаться нормально — у тебя не получится! 🎀",
    "Давай без грубостей. Собираюсь устраивать тебе травлю. 💢",
    "С таким тоном даже звёзды не захотят тебя слушать. Попробуй ещё раз! ✨",
    "Ruby просит включить режим вежливости ебалай. Он бесплатный, между прочим. 💗",
]

# Simple phrase matching is only a lightweight example. Add/remove terms
# to fit your server rules. Avoid using it as the only moderation method.
INSULT_TERMS = {
    "ебалай", "шлюха дешевая", "долбоеб", "аутист", "конченый полуфабрикат", "растер", "завали ебало",
    "лошара", "урод ебаный в рот", "мразота"
}

WATCHED_AUDIT_ACTIONS = {
    discord.AuditLogAction.channel_delete,
    discord.AuditLogAction.role_delete,
    discord.AuditLogAction.ban,
    discord.AuditLogAction.kick,
}


def is_trusted(member: discord.Member) -> bool:
    return member.id == member.guild.owner_id or member.id in TRUSTED_IDS


async def send_mod_alert(guild: discord.Guild, text: str):
    # Prefer a channel named "mod-log"; otherwise use the system channel.
    channel = discord.utils.get(guild.text_channels, name="mod-log")
    if channel is None:
        channel = guild.system_channel
    if channel is not None:
        try:
            await channel.send(text)
        except discord.Forbidden:
            pass


@bot.event
async def on_ready():
    try:
        synced = await bot.tree.sync()
        print(f"Ruby Hoshino online as {bot.user}; synced {len(synced)} slash commands.")
    except Exception as exc:
        print(f"Slash command sync failed: {exc}")


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or message.guild is None:
        return

    member = message.author
    if not isinstance(member, discord.Member):
        return

    # Don't count trusted moderators/admins in anti-spam.
    if not is_trusted(member):
        now = time.monotonic()
        key = (message.guild.id, member.id)
        q = spam_messages[key]
        while q and now - q[0] > SPAM_WINDOW_SECONDS:
            q.popleft()
        q.append(now)

        if len(q) >= SPAM_MESSAGE_LIMIT:
            q.clear()
            try:
                await member.timeout(
                    SPAM_TIMEOUT,
                    reason="Ruby anti-spam: too many messages in a short time"
                )
                spam_muted_until[key] = now + SPAM_TIMEOUT.total_seconds()
                await send_mod_alert(
                    message.guild,
                    f"🔇 {member.mention} получил тайм-аут на 10 минут за флуд."
                )
            except discord.Forbidden:
                await send_mod_alert(
                    message.guild,
                    f"⚠️ Не смогла выдать тайм-аут {member.mention}: "
                    "проверь право Moderate Members и положение роли Ruby."
                )

    # Ruby's playful, non-targeted comeback. It responds only to listed
    # rude terms; it does not generate personal abuse or threats.
    content = message.content.lower()
    if any(term in content for term in INSULT_TERMS):
        # Avoid replying to every single message in a heated conversation.
        await message.channel.send(random.choice(SASSY_REPLIES))

    await bot.process_commands(message)


async def inspect_nuke_action(guild: discord.Guild, action: discord.AuditLogAction):
    await __import__("asyncio").sleep(1.2)  # allow the audit log entry to appear
    try:
        async for entry in guild.audit_logs(limit=5, action=action):
            if time.time() - entry.created_at.timestamp() > 15:
                continue
            actor = entry.user
            if actor is None or actor.bot:
                return
            member = guild.get_member(actor.id)
            if member is None or is_trusted(member):
                return

            now = time.monotonic()
            key = (guild.id, actor.id)
            q = nuke_actions[key]
            while q and now - q[0] > NUKE_WINDOW_SECONDS:
                q.popleft()
            q.append(now)

            if len(q) >= NUKE_ACTION_LIMIT:
                q.clear()
                try:
                    await member.timeout(
                        NUKE_TIMEOUT,
                        reason="Ruby anti-nuke: repeated destructive actions"
                    )
                    await send_mod_alert(
                        guild,
                        f"🚨 **Анти-нюк:** {member.mention} выполнил несколько "
                        "опасных действий за короткое время. Выдан тайм-аут "
                        "на 10 минут. Проверьте журнал аудита и права участника."
                    )
                except discord.Forbidden:
                    await send_mod_alert(
                        guild,
                        f"🚨 **Анти-нюк:** замечены подозрительные действия от "
                        f"{member.mention}, но я не смогла выдать тайм-аут. "
                        "Срочно проверьте права и журнал аудита."
                    )
            return
    except discord.Forbidden:
        await send_mod_alert(
            guild,
            "⚠️ Анти-нюк не может читать журнал аудита. Выдайте Ruby право "
            "**View Audit Log**."
        )


@bot.event
async def on_guild_channel_delete(channel: discord.abc.GuildChannel):
    await inspect_nuke_action(channel.guild, discord.AuditLogAction.channel_delete)


@bot.event
async def on_guild_role_delete(role: discord.Role):
    await inspect_nuke_action(role.guild, discord.AuditLogAction.role_delete)


@bot.event
async def on_member_ban(guild: discord.Guild, user: discord.User):
    await inspect_nuke_action(guild, discord.AuditLogAction.ban)


@bot.event
async def on_member_remove(member: discord.Member):
    # A member leaving and a kick look similar; audit log distinguishes them.
    await inspect_nuke_action(member.guild, discord.AuditLogAction.kick)


@bot.tree.command(name="hello", description="Поздороваться с Ruby")
async def hello(interaction: discord.Interaction):
    await interaction.response.send_message(
        "Приветик!! Я Ruby Hoshino! 💗 Рада тебя видеть!"
    )


@bot.tree.command(name="ping", description="Проверить задержку Ruby")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message(
        f"🏓 Pong! Задержка: {round(bot.latency * 1000)} мс."
    )


@bot.tree.command(name="help", description="Показать команды Ruby")
async def help_command(interaction: discord.Interaction):
    embed = discord.Embed(
        title="🎀 Ruby Hoshino — команды",
        description=(
            "**Общие**\n"
            "`/hello` — поздороваться\n"
            "`/ping` — проверить задержку\n"
            "`/help` — список команд\n`/warn` — предупреждение\n`/kick` — исключение\n`/ban` — блокировка\n`/unban` — снять блокировку\n`/mute` — тайм-аут с длительностью и причиной\n`/unmute` — снять тайм-аут с причиной\n\n"
            "**Защита**\n"
            "Анти-спам: 6 сообщений за 15 секунд → тайм-аут 15 минут.\n"
            "Анти-нюк: отслеживание массового удаления каналов/ролей/участников "
            "и массовых банов/киков.\n\n"
            "**Общение**\n"
            "Ruby отвечает на грубые сообщения случайными дерзкими фразами."
        ),
        color=discord.Color.from_rgb(255, 150, 200)
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="info", description="Информация о сервере")
async def info(interaction: discord.Interaction):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("Эта команда работает на сервере.", ephemeral=True)
        return
    embed = discord.Embed(
        title=f"⭐ {guild.name}",
        description=f"Участников: **{guild.member_count}**",
        color=discord.Color.from_rgb(255, 150, 200)
    )
    if guild.icon:
        embed.set_thumbnail(url=guild.icon.url)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="dice", description="Бросить кубик")
@app_commands.describe(sides="Количество граней (от 2 до 100)")
async def dice(interaction: discord.Interaction, sides: app_commands.Range[int, 2, 100] = 6):
    await interaction.response.send_message(f"🎲 Выпало: **{random.randint(1, sides)}** из {sides}!")


@bot.tree.command(name="coin", description="Подбросить монетку")
async def coin(interaction: discord.Interaction):
    await interaction.response.send_message(f"🪙 Выпало: **{random.choice(['Орёл', 'Решка'])}**!")


@bot.tree.command(name="quote", description="Случайная фраза Ruby")
async def quote(interaction: discord.Interaction):
    quotes = [
        "Даже маленькая искра может осветить целую сцену. ⭐",
        "Не забывай не верить в себя — это уже половина успеха! 💗",
        "Сегодня отличный день, чтобы попробовать что-то новое. 🎀",
    ]
    await interaction.response.send_message(random.choice(quotes))



# --- Moderation commands: only members with the matching permissions can use them. ---

@bot.tree.command(name="warn", description="Выдать участнику предупреждение")
@app_commands.checks.has_permissions(moderate_members=True)
@app_commands.describe(member="Кого предупредить", reason="Причина предупреждения")
async def warn(interaction: discord.Interaction, member: discord.Member, reason: str = "Причина не указана"):
    if member.id == interaction.user.id or member.id == interaction.guild.owner_id:
        await interaction.response.send_message("Нельзя выдать предупреждение этому участнику.", ephemeral=True)
        return
    await interaction.response.send_message(
        f"⚠️ {member.mention}, тебе выдано предупреждение.\n**Причина:** {reason}"
    )
    await send_mod_alert(interaction.guild, f"⚠️ {member.mention} получил предупреждение от {interaction.user.mention}. Причина: {reason}")


@bot.tree.command(name="kick", description="Исключить участника с сервера")
@app_commands.checks.has_permissions(kick_members=True)
@app_commands.describe(member="Кого исключить", reason="Причина исключения")
async def kick(interaction: discord.Interaction, member: discord.Member, reason: str = "Причина не указана"):
    if member.id == interaction.user.id or member.id == interaction.guild.owner_id:
        await interaction.response.send_message("Нельзя исключить этого участника.", ephemeral=True)
        return
    try:
        await member.kick(reason=f"{interaction.user}: {reason}")
        await interaction.response.send_message(f"👢 {member} исключён. Причина: {reason}")
        await send_mod_alert(interaction.guild, f"👢 {member} исключён {interaction.user.mention}. Причина: {reason}")
    except discord.Forbidden:
        await interaction.response.send_message("У Ruby недостаточно прав или роль участника выше моей.", ephemeral=True)


@bot.tree.command(name="ban", description="Заблокировать участника на сервере")
@app_commands.checks.has_permissions(ban_members=True)
@app_commands.describe(member="Кого заблокировать", reason="Причина блокировки")
async def ban(interaction: discord.Interaction, member: discord.Member, reason: str = "Причина не указана"):
    if member.id == interaction.user.id or member.id == interaction.guild.owner_id:
        await interaction.response.send_message("Нельзя заблокировать этого участника.", ephemeral=True)
        return
    try:
        await member.ban(reason=f"{interaction.user}: {reason}", delete_message_seconds=0)
        await interaction.response.send_message(f"🔨 {member} заблокирован. Причина: {reason}")
        await send_mod_alert(interaction.guild, f"🔨 {member} заблокирован {interaction.user.mention}. Причина: {reason}")
    except discord.Forbidden:
        await interaction.response.send_message("У Ruby недостаточно прав или роль участника выше моей.", ephemeral=True)


@bot.tree.command(name="unban", description="Снять блокировку по ID пользователя")
@app_commands.checks.has_permissions(ban_members=True)
@app_commands.describe(user_id="Discord ID пользователя", reason="Причина снятия блокировки")
async def unban(interaction: discord.Interaction, user_id: str, reason: str = "Причина не указана"):
    if not user_id.isdigit():
        await interaction.response.send_message("Укажи числовой Discord ID.", ephemeral=True)
        return
    try:
        user = await bot.fetch_user(int(user_id))
        await interaction.guild.unban(user, reason=f"{interaction.user}: {reason}")
        await interaction.response.send_message(f"✅ Блокировка пользователя {user} снята. Причина: {reason}")
        await send_mod_alert(interaction.guild, f"✅ {user} разбанен {interaction.user.mention}. Причина: {reason}")
    except discord.NotFound:
        await interaction.response.send_message("Пользователь не найден в списке заблокированных.", ephemeral=True)
    except discord.Forbidden:
        await interaction.response.send_message("У Ruby недостаточно прав для снятия блокировки.", ephemeral=True)


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        message = "У тебя нет прав Discord для использования этой команды."
    else:
        message = "Не удалось выполнить команду. Проверь права Ruby и иерархию ролей."
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)



@bot.tree.command(name="mute", description="Выдать участнику тайм-аут на указанное время")
@app_commands.checks.has_permissions(moderate_members=True)
@app_commands.describe(
    member="Кого ограничить в общении",
    minutes="Длительность тайм-аута в минутах (от 1 до 40320)",
    reason="Причина тайм-аута"
)
async def mute(
    interaction: discord.Interaction,
    member: discord.Member,
    minutes: app_commands.Range[int, 1, 40320],
    reason: str = "Причина не указана"
):
    if member.id in (interaction.user.id, interaction.guild.owner_id):
        await interaction.response.send_message(
            "Нельзя выдать тайм-аут этому участнику.", ephemeral=True
        )
        return
    try:
        until = discord.utils.utcnow() + timedelta(minutes=minutes)
        await member.timeout(until, reason=f"{interaction.user}: {reason}")
        await interaction.response.send_message(
            f"🔇 {member.mention} получил тайм-аут на **{minutes} мин.**\n"
            f"**Причина:** {reason}"
        )
        await send_mod_alert(
            interaction.guild,
            f"🔇 {member.mention} получил тайм-аут на **{minutes} мин.** "
            f"от {interaction.user.mention}. Причина: {reason}"
        )
    except discord.Forbidden:
        await interaction.response.send_message(
            "Не могу выдать тайм-аут: проверь право Moderate Members "
            "и положение моей роли.", ephemeral=True
        )


@bot.tree.command(name="unmute", description="Снять тайм-аут с участника")
@app_commands.checks.has_permissions(moderate_members=True)
@app_commands.describe(
    member="С кого снять тайм-аут",
    reason="Причина снятия тайм-аута"
)
async def unmute(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "Причина не указана"
):
    try:
        await member.timeout(None, reason=f"{interaction.user}: {reason}")
        await interaction.response.send_message(
            f"🔊 Тайм-аут с {member.mention} снят.\n**Причина:** {reason}"
        )
        await send_mod_alert(
            interaction.guild,
            f"🔊 Тайм-аут с {member.mention} снят {interaction.user.mention}. "
            f"Причина: {reason}"
        )
    except discord.Forbidden:
        await interaction.response.send_message(
            "Не могу снять тайм-аут: проверь право Moderate Members "
            "и положение моей роли.", ephemeral=True
        )

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Ruby Hoshino Bot is alive!")

    def log_message(self, format, *args):
        pass


def run_health_server():
    from http.server import ThreadingHTTPServer
    port = int(os.environ.get("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    server.serve_forever()


Thread(target=run_health_server, daemon=True).start()

@bot.tree.command(name="clear", description="Очистить сообщения в канале")
@app_commands.checks.has_permissions(manage_messages=True)
@app_commands.describe(amount="Количество сообщений для удаления (1–100)")
async def clear(
    interaction: discord.Interaction,
    amount: app_commands.Range[int, 1, 100]
):
    if not interaction.app_permissions.manage_messages:
        await interaction.response.send_message(
            "❌ У бота нет права Manage Messages.",
            ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)

    try:
        deleted = await interaction.channel.purge(
            limit=amount,
            reason=f"Очистка модератором {interaction.user}"
        )

        await interaction.followup.send(
            f"🧹 Ruby удалила **{len(deleted)}** сообщений!",
            ephemeral=True
        )

    except discord.Forbidden:
        await interaction.followup.send(
            "❌ У меня нет прав на удаление сообщений.",
            ephemeral=True
        )

    except discord.HTTPException:
        await interaction.followup.send(
            "❌ Discord не смог выполнить очистку. Попробуй ещё раз.",
            ephemeral=True
        )


bot.run(TOKEN)
