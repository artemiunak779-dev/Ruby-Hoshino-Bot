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
log = logging.getLogger("ruby")

TOKEN = os.getenv("DISCORD_TOKEN")
AI_API_KEY = os.getenv("AI_API_KEY")
AI_BASE_URL = os.getenv("AI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
AI_MODEL = os.getenv("AI_MODEL", "gpt-4o-mini")
DB_PATH = os.getenv("DB_PATH", "ruby.sqlite3")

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

# --- Render health check: opens the PORT required by a Render Web Service ---
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Ruby Hoshino is online")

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
    await DB.execute("""CREATE TABLE IF NOT EXISTS levels (
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        xp INTEGER NOT NULL DEFAULT 0,
        last_award INTEGER NOT NULL DEFAULT 0,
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
