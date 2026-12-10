import os
import json
import time
import asyncio
import datetime
from collections import deque
from threading import Thread

import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv
from flask import Flask
from groq import Groq
import yt_dlp

# =====================================================================
# 1. CONFIGURATION & INITIALIZATION
# =====================================================================
load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")

PREFIX = "!"
FAQ_FILE = "faqs.json"
SUDO_FILE = "sudo_users.json"
START_TIME = time.time()

# Optional: Add your Discord User ID inside this set as a backup (e.g., {123456789012345678})
OWNER_IDS: set[int] = set()

ai_client = Groq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None

channel_memory: dict[int, list[dict[str, str]]] = {}
MAX_MEMORY_TURNS = 6

copy_sessions: dict[int, set[int]] = {}
music_queues: dict[int, deque[dict]] = {}
now_playing: dict[int, dict] = {}

YTDL_OPTIONS = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
    "default_search": "ytsearch1",
    "source_address": "0.0.0.0",
    "extractor_args": {
        "youtube": {
            "player_client": ["android", "ios", "web"],
        }
    },
}

FFMPEG_OPTIONS = {
    "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
    "options": "-vn",
}

ytdl = yt_dlp.YoutubeDL(YTDL_OPTIONS)

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.presences = True
intents.voice_states = True

bot = commands.Bot(
    command_prefix=PREFIX,
    intents=intents,
    help_command=None,
    case_insensitive=True,
)

# =====================================================================
# 2. SUDO ACCESS CONTROL ENGINE
# =====================================================================
def load_sudo_users() -> set[int]:
    if not os.path.exists(SUDO_FILE):
        save_sudo_users(set())
        return set()
    try:
        with open(SUDO_FILE, "r", encoding="utf-8") as f:
            return set(int(uid) for uid in json.load(f))
    except (json.JSONDecodeError, IOError, ValueError):
        return set()


def save_sudo_users(users: set[int]) -> None:
    with open(SUDO_FILE, "w", encoding="utf-8") as f:
        json.dump(list(users), f, indent=4)


sudo_users = load_sudo_users()


def is_sudo_user(user_id: int) -> bool:
    if user_id in OWNER_IDS or user_id in sudo_users:
        return True
    if bot.owner_id and user_id == bot.owner_id:
        return True
    if bot.owner_ids and user_id in bot.owner_ids:
        return True
    return False


def sudo_only():
    async def predicate(ctx: commands.Context) -> bool:
        if is_sudo_user(ctx.author.id):
            return True
        raise commands.CheckFailure("🚫 **Sudo Only:** Only authorized sudo users can use music and copy commands.")
    return commands.check(predicate)


# =====================================================================
# 3. KEEP-ALIVE WEB SERVER
# =====================================================================
app = Flask(__name__)


@app.route("/")
def home():
    return "Bot is online and running!"


def run_web_server():
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)


def start_keep_alive():
    t = Thread(target=run_web_server, daemon=True)
    t.start()


# =====================================================================
# 4. FAQ & AUTO-REPLY STORAGE ENGINE
# =====================================================================
DEFAULT_FAQS = {
    "ip": "Our server IP is `play.example.com` (Version 1.21+).",
    "website": "Visit our official website at https://example.com",
    "rules": "Please read <#rules> and treat everyone with respect!",
    "support": "Need help? Use `!ask <your question>` or open a ticket in <#support>.",
}


def load_faqs() -> dict[str, str]:
    if not os.path.exists(FAQ_FILE):
        save_faqs(DEFAULT_FAQS)
        return DEFAULT_FAQS.copy()
    try:
        with open(FAQ_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, IOError):
        return DEFAULT_FAQS.copy()


def save_faqs(data: dict[str, str]) -> None:
    with open(FAQ_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4, ensure_ascii=False)


faqs = load_faqs()

# =====================================================================
# 5. HELPER FUNCTIONS (EMBEDS, AI & MUSIC ENGINE)
# =====================================================================
def create_embed(
    title: str,
    description: str = "",
    color: discord.Color = discord.Color.blurple(),
) -> discord.Embed:
    embed = discord.Embed(
        title=title,
        description=description,
        color=color,
        timestamp=datetime.datetime.now(datetime.timezone.utc),
    )
    if bot.user:
        embed.set_footer(text=f"{bot.user.name} • Prefix: {PREFIX}", icon_url=bot.user.display_avatar.url)
    return embed


def format_duration(seconds: int | float | None) -> str:
    if not seconds:
        return "Live / Unknown"
    seconds = int(seconds)
    mins, secs = divmod(seconds, 60)
    hours, mins = divmod(mins, 60)
    return f"{hours}:{mins:02d}:{secs:02d}" if hours else f"{mins}:{secs:02d}"


def _sync_extract(query: str) -> dict:
    is_url = query.startswith(("http://", "https://"))
    try:
        data = ytdl.extract_info(query, download=False)
    except Exception:
        if is_url:
            raise
        data = ytdl.extract_info(f"scsearch1:{query}", download=False)

    if "entries" in data:
        if not data["entries"]:
            if not is_url:
                data = ytdl.extract_info(f"scsearch1:{query}", download=False)
            if not data.get("entries"):
                raise ValueError("No matching audio found.")
        data = data["entries"][0]
    return data


async def extract_track(query: str, requester: str) -> dict:
    loop = asyncio.get_running_loop()
    data = await loop.run_in_executor(None, lambda: _sync_extract(query))
    return {
        "title": data.get("title", "Unknown Track"),
        "stream_url": data["url"],
        "webpage_url": data.get("webpage_url", query),
        "duration": format_duration(data.get("duration")),
        "requester": requester,
    }


def play_next_in_queue(guild: discord.Guild, text_channel: discord.abc.Messageable):
    queue = music_queues.get(guild.id)
    vc = guild.voice_client
    if not vc or not vc.is_connected():
        now_playing.pop(guild.id, None)
        return

    if not queue:
        now_playing.pop(guild.id, None)
        return

    next_track = queue.popleft()
    now_playing[guild.id] = next_track

    source = discord.FFmpegPCMAudio(next_track["stream_url"], **FFMPEG_OPTIONS)
    audio = discord.PCMVolumeTransformer(source, volume=0.6)

    def after_playing(err):
        if err:
            print(f"Player error in {guild.name}: {err}", flush=True)
        play_next_in_queue(guild, text_channel)

    vc.play(audio, after=after_playing)
    embed = create_embed(
        title="🎶 Now Playing",
        description=f"**[{next_track['title']}]({next_track['webpage_url']})**\nDuration: `{next_track['duration']}` • Requested by: **{next_track['requester']}**",
        color=discord.Color.purple(),
    )
    asyncio.run_coroutine_threadsafe(text_channel.send(embed=embed), bot.loop)


async def generate_ai_answer(channel_id: int, user_name: str, question: str) -> str:
    if not ai_client:
        return "ℹ️ **AI answers are currently turned off.** Check your `GROQ_API_KEY`."

    history = channel_memory.setdefault(channel_id, [])
    messages = [
        {
            "role": "system",
            "content": (
                "You are a helpful, friendly Discord server assistant. "
                "Keep answers clear, accurate, and under 1800 characters."
            ),
        }
    ]

    for item in history[-(MAX_MEMORY_TURNS * 2):]:
        messages.append(item)

    messages.append({"role": "user", "content": f"{user_name}: {question}"})

    models_to_try = ["llama-3.3-70b-versatile", "llama-3.1-8b-instant", "gemma2-9b-it"]
    last_error = None

    for model_name in models_to_try:
        try:
            completion = await asyncio.to_thread(
                ai_client.chat.completions.create,
                model=model_name,
                messages=messages,
                temperature=0.7,
                max_tokens=700,
            )
            answer = completion.choices[0].message.content.strip()

            history.append({"role": "user", "content": f"{user_name}: {question}"})
            history.append({"role": "assistant", "content": answer})
            if len(history) > MAX_MEMORY_TURNS * 2:
                channel_memory[channel_id] = history[-(MAX_MEMORY_TURNS * 2):]

            return answer
        except Exception as e:
            last_error = e
            continue

    return f"❌ **AI Error:** Could not reach Groq (`{last_error}`). Check that your `GROQ_API_KEY` is valid."


def split_message(text: str, limit: int = 1950) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks = []
    while text:
        if len(text) <= limit:
            chunks.append(text)
            break
        split_idx = text.rfind("\n", 0, limit)
        if split_idx == -1:
            split_idx = text.rfind(" ", 0, limit)
        if split_idx == -1:
            split_idx = limit
        chunks.append(text[:split_idx])
        text = text[split_idx:].lstrip()
    return chunks


# =====================================================================
# 6. BOT EVENTS, COPY MODE & AUTO-REPLY LISTENER
# =====================================================================
@bot.event
async def on_ready():
    app_info = await bot.application_info()
    if app_info.owner:
        OWNER_IDS.add(app_info.owner.id)
    print("==========================================", flush=True)
    print(f"✅ Logged in as: {bot.user} (ID: {bot.user.id})", flush=True)
    print(f"✅ Bot Owner ID(s): {OWNER_IDS}", flush=True)
    print(f"✅ Sudo User ID(s): {sudo_users}", flush=True)
    print(f"✅ Connected to {len(bot.guilds)} server(s)", flush=True)
    print("==========================================", flush=True)
    if not rotate_status.is_running():
        rotate_status.start()


@tasks.loop(minutes=5)
async def rotate_status():
    statuses = [
        discord.Activity(type=discord.ActivityType.listening, name=f"{PREFIX}help | {PREFIX}play"),
        discord.Activity(type=discord.ActivityType.watching, name=f"{len(bot.guilds)} servers"),
        discord.Game(name=f"{PREFIX}ask | {PREFIX}help"),
    ]
    current = statuses[int(time.time() // 300) % len(statuses)]
    await bot.change_presence(status=discord.Status.online, activity=current)


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return

    content_clean = message.content.strip()
    content_lower = content_clean.lower()

    if content_lower == f"{PREFIX}stop copy":
        if not is_sudo_user(message.author.id):
            await message.reply("🚫 **Sudo Only:** Only authorized sudo users can use Copy Mode.")
            return
        copy_sessions.get(message.channel.id, set()).discard(message.author.id)
        await message.reply("🛑 Stopped copying your messages!")
        return

    if content_lower == f"{PREFIX}start copy":
        if not is_sudo_user(message.author.id):
            await message.reply("🚫 **Sudo Only:** Only authorized sudo users can use Copy Mode.")
            return
        copy_sessions.setdefault(message.channel.id, set()).add(message.author.id)
        await message.reply("🦜 **Copy Mode ON!** I will now repeat everything you type here. Type `!stopcopy` to stop.")
        return

    if message.content.startswith(PREFIX):
        await bot.process_commands(message)
        return

    active_copiers = copy_sessions.get(message.channel.id, set())
    if message.author.id in active_copiers and is_sudo_user(message.author.id):
        if message.content:
            safe_mentions = discord.AllowedMentions(everyone=False, roles=False, users=True)
            await message.channel.send(message.content, allowed_mentions=safe_mentions)
        elif message.attachments:
            for attachment in message.attachments:
                await message.channel.send(attachment.url)
        return

    explicit_mention = bot.user and (
        f"<@{bot.user.id}>" in message.content or f"<@!{bot.user.id}>" in message.content
    )
    if explicit_mention:
        cleaned_question = (
            message.content.replace(f"<@{bot.user.id}>", "")
            .replace(f"<@!{bot.user.id}>", "")
            .strip()
        )
        if not cleaned_question:
            await message.reply(f"👋 Hi {message.author.mention}! Ask me anything using `{PREFIX}ask <your question>` or type `{PREFIX}help`.")
            return

        async with message.channel.typing():
            answer = await generate_ai_answer(message.channel.id, message.author.display_name, cleaned_question)
            for chunk in split_message(answer):
                await message.reply(chunk, mention_author=False)
        return

    words = set(content_lower.replace("?", "").replace("!", "").replace(".", "").split())
    for trigger, reply_text in faqs.items():
        trigger_lower = trigger.lower()
        if trigger_lower == content_lower or trigger_lower in words:
            embed = create_embed(
                title=f"💡 Auto-Reply: {trigger.capitalize()}",
                description=reply_text,
                color=discord.Color.green(),
            )
            await message.reply(embed=embed, mention_author=False)
            break


@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError):
    if isinstance(error, commands.CheckFailure):
        await ctx.reply(str(error), delete_after=10)
    elif isinstance(error, commands.CommandNotFound):
        raw_text = ctx.message.content[len(PREFIX):].strip()
        if raw_text.endswith("?") and len(raw_text) > 3:
            async with ctx.typing():
                answer = await generate_ai_answer(ctx.channel.id, ctx.author.display_name, raw_text)
                for chunk in split_message(answer):
                    await ctx.reply(chunk, mention_author=False)
            return
        await ctx.reply(f"❓ Unknown command. Type `{PREFIX}help` to see all commands.", delete_after=10)
    elif isinstance(error, commands.MissingRequiredArgument):
        await ctx.reply(f"⚠️ Missing argument! Check `{PREFIX}help` for proper usage.")
    elif isinstance(error, commands.MissingPermissions):
        await ctx.reply("🚫 You don't have permission to use that command.")
    else:
        await ctx.reply(f"⚠️ An error occurred: `{error}`")


# =====================================================================
# 7. SUDO MANAGEMENT COMMANDS
# =====================================================================
@bot.command(name="addsudo", aliases=["sudo"])
@sudo_only()
async def add_sudo_command(ctx: commands.Context, member: discord.Member):
    if member.bot:
        await ctx.reply("⚠️ You cannot grant sudo to a bot.")
        return
    sudo_users.add(member.id)
    save_sudo_users(sudo_users)
    await ctx.reply(f"✅ Added **{member.display_name}** (`{member.id}`) to Sudo Users.")


@bot.command(name="removesudo", aliases=["delsudo", "unsudo"])
@sudo_only()
async def remove_sudo_command(ctx: commands.Context, member: discord.Member):
    if member.id in OWNER_IDS:
        await ctx.reply("🚫 You cannot remove the bot owner from sudo.")
        return
    if member.id in sudo_users:
        sudo_users.discard(member.id)
        save_sudo_users(sudo_users)
        await ctx.reply(f"🗑️ Removed **{member.display_name}** from Sudo Users.")
    else:
        await ctx.reply(f"ℹ️ **{member.display_name}** is not in the Sudo Users list.")


@bot.command(name="sudolist", aliases=["sudos"])
@sudo_only()
async def sudo_list_command(ctx: commands.Context):
    all_ids = OWNER_IDS | sudo_users
    lines = [f"• <@{uid}> (`{uid}`){' — **Owner**' if uid in OWNER_IDS else ''}" for uid in all_ids]
    embed = create_embed(
        title="🔐 Authorized Sudo Users",
        description="\n".join(lines) if lines else "No sudo users configured.",
        color=discord.Color.gold(),
    )
    await ctx.send(embed=embed)


# =====================================================================
# 8. MUSIC COMMANDS (SUDO ONLY)
# =====================================================================
async def ensure_voice(ctx: commands.Context) -> discord.VoiceClient | None:
    if not ctx.author.voice or not ctx.author.voice.channel:
        await ctx.reply("⚠️ Join a voice channel first!")
        return None

    channel = ctx.author.voice.channel
    vc = ctx.voice_client
    if vc and vc.is_connected():
        if vc.channel != channel:
            await vc.move_to(channel)
        await ctx.guild.change_voice_state(channel=channel, self_mute=False, self_deaf=True)
        return vc

    if vc:
        await vc.disconnect(force=True)
    await ctx.guild.change_voice_state(channel=None)
    await asyncio.sleep(1.0)

    try:
        vc = await channel.connect(timeout=30.0, reconnect=False, self_mute=False, self_deaf=True)
        await ctx.guild.change_voice_state(channel=channel, self_mute=False, self_deaf=True)
        return vc
    except asyncio.TimeoutError:
        if ctx.voice_client and ctx.voice_client.is_connected():
            await ctx.guild.change_voice_state(channel=channel, self_mute=False, self_deaf=True)
            return ctx.voice_client
        raise


@bot.command(name="join", aliases=["connect"])
@sudo_only()
async def join_command(ctx: commands.Context):
    try:
        vc = await ensure_voice(ctx)
        if vc:
            await ctx.reply(f"🔊 Joined **{vc.channel.name}**!")
    except asyncio.TimeoutError:
        await ctx.reply("⚠️ Voice connection timed out. Try `!join` again in a few seconds.")


@bot.command(name="play", aliases=["p"])
@sudo_only()
async def play_command(ctx: commands.Context, *, query: str):
    try:
        vc = await ensure_voice(ctx)
    except asyncio.TimeoutError:
        await ctx.reply("⚠️ Voice connection timed out. Make sure I have **Connect** & **Speak** permissions.")
        return

    if not vc:
        return

    async with ctx.typing():
        try:
            track = await extract_track(query, ctx.author.display_name)
        except Exception as e:
            await ctx.reply(f"❌ Could not load audio: `{e}`")
            return

    queue = music_queues.setdefault(ctx.guild.id, deque())
    queue.append(track)

    if not vc.is_playing() and not vc.is_paused():
        play_next_in_queue(ctx.guild, ctx.channel)
    else:
        embed = create_embed(
            title="➕ Added to Queue",
            description=f"**[{track['title']}]({track['webpage_url']})**\nDuration: `{track['duration']}` • Position: `#{len(queue)}`",
            color=discord.Color.blue(),
        )
        await ctx.reply(embed=embed)


@bot.command(name="pause")
@sudo_only()
async def pause_command(ctx: commands.Context):
    vc = ctx.voice_client
    if vc and vc.is_playing():
        vc.pause()
        await ctx.reply("⏸️ Paused playback. Type `!resume` to continue.")
    else:
        await ctx.reply("ℹ️ Nothing is currently playing.")


@bot.command(name="resume")
@sudo_only()
async def resume_command(ctx: commands.Context):
    vc = ctx.voice_client
    if vc and vc.is_paused():
        vc.resume()
        await ctx.reply("▶️ Resumed playback!")
    else:
        await ctx.reply("ℹ️ Playback isn't paused right now.")


@bot.command(name="skip", aliases=["next", "s"])
@sudo_only()
async def skip_command(ctx: commands.Context):
    vc = ctx.voice_client
    if vc and (vc.is_playing() or vc.is_paused()):
        vc.stop()
        await ctx.reply("⏭️ Skipped!")
    else:
        await ctx.reply("ℹ️ Nothing is playing to skip.")


@bot.command(name="queue", aliases=["qlist"])
async def queue_command(ctx: commands.Context):
    current = now_playing.get(ctx.guild.id)
    queue = music_queues.get(ctx.guild.id, deque())

    if not current and not queue:
        await ctx.reply("📭 The music queue is empty. Use `!play <song name or URL>` to start!")
        return

    lines = []
    if current:
        lines.append(f"**Now Playing:** [{current['title']}]({current['webpage_url']}) (`{current['duration']}`)\n")

    if queue:
        lines.append("**Up Next:**")
        for idx, item in enumerate(list(queue)[:10], start=1):
            lines.append(f"`{idx}.` [{item['title']}]({item['webpage_url']}) (`{item['duration']}`)")
        if len(queue) > 10:
            lines.append(f"*...and {len(queue) - 10} more track(s)*")

    embed = create_embed(
        title="🎵 Music Queue",
        description="\n".join(lines),
        color=discord.Color.purple(),
    )
    await ctx.send(embed=embed)


@bot.command(name="stop")
@sudo_only()
async def stop_command(ctx: commands.Context):
    music_queues.pop(ctx.guild.id, None)
    now_playing.pop(ctx.guild.id, None)
    vc = ctx.voice_client
    if vc and (vc.is_playing() or vc.is_paused()):
        vc.stop()
    await ctx.reply("⏹️ Stopped music and cleared the queue.")


@bot.command(name="leave", aliases=["disconnect", "dc"])
@sudo_only()
async def leave_command(ctx: commands.Context):
    music_queues.pop(ctx.guild.id, None)
    now_playing.pop(ctx.guild.id, None)
    vc = ctx.voice_client
    if vc and vc.is_connected():
        await vc.disconnect(force=True)
        await ctx.reply("👋 Disconnected from voice channel.")
    else:
        await ctx.reply("ℹ️ I'm not in a voice channel right now.")


# =====================================================================
# 9. COPY, AI & UTILITY COMMANDS
# =====================================================================
@bot.command(name="help", aliases=["commands", "h"])
async def help_command(ctx: commands.Context):
    embed = create_embed(
        title="🤖 All Bot Commands",
        description=f"**Prefix:** `{PREFIX}` • Music, AI Q&A, Copy Mode & Auto-Replies",
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name="🎵 Music Commands (Sudo Only)",
        value=(
            f"`{PREFIX}join` — Join your current voice channel\n"
            f"`{PREFIX}play <song or URL>` — Play or queue a track\n"
            f"`{PREFIX}pause` / `{PREFIX}resume` — Pause or resume audio\n"
            f"`{PREFIX}skip` — Skip to the next song\n"
            f"`{PREFIX}queue` — View the current playlist\n"
            f"`{PREFIX}stop` / `{PREFIX}leave` — Stop music or leave voice channel"
        ),
        inline=False,
    )
    embed.add_field(
        name="🦜 Copy / Mimic Commands (Sudo Only)",
        value=(
            f"`{PREFIX}startcopy` — Repeat everything you chat in this channel\n"
            f"`{PREFIX}stopcopy` (or `{PREFIX}stop copy`) — Stop copying you"
        ),
        inline=False,
    )
    embed.add_field(
        name="🔐 Sudo Management (Sudo Only)",
        value=(
            f"`{PREFIX}addsudo @user` — Allow a user to use music & copy\n"
            f"`{PREFIX}removesudo @user` — Remove sudo access\n"
            f"`{PREFIX}sudolist` — View authorized sudo users"
        ),
        inline=False,
    )
    embed.add_field(
        name="🧠 Q&A & Utility",
        value=(
            f"`{PREFIX}ask <question>` / `@Mention <question>` — Ask AI\n"
            f"`{PREFIX}resetai` / `{PREFIX}faqs` / `{PREFIX}ping` / `{PREFIX}serverinfo` / `{PREFIX}userinfo`"
        ),
        inline=False,
    )
    await ctx.send(embed=embed)


@bot.command(name="startcopy", aliases=["copy", "mimic"])
@sudo_only()
async def start_copy_command(ctx: commands.Context):
    copy_sessions.setdefault(ctx.channel.id, set()).add(ctx.author.id)
    await ctx.reply("🦜 **Copy Mode ON!** I will now repeat everything you type here. Type `!stopcopy` to stop.")


@bot.command(name="stopcopy", aliases=["uncopy", "stopmimic"])
@sudo_only()
async def stop_copy_command(ctx: commands.Context):
    active_copiers = copy_sessions.get(ctx.channel.id, set())
    if ctx.author.id in active_copiers:
        active_copiers.discard(ctx.author.id)
        await ctx.reply("🛑 Stopped copying your messages!")
    else:
        await ctx.reply("ℹ️ Copy Mode wasn't active for you here. Type `!startcopy` to turn it on.")


@bot.command(name="ask", aliases=["q", "question", "ai"])
@commands.cooldown(1, 3, commands.BucketType.user)
async def ask_command(ctx: commands.Context, *, question: str):
    async with ctx.typing():
        answer = await generate_ai_answer(ctx.channel.id, ctx.author.display_name, question)
        chunks = split_message(answer)
        for i, chunk in enumerate(chunks):
            if i == 0:
                await ctx.reply(chunk, mention_author=False)
            else:
                await ctx.send(chunk)


@bot.command(name="resetai", aliases=["clearmemory"])
async def reset_ai_command(ctx: commands.Context):
    channel_memory.pop(ctx.channel.id, None)
    await ctx.reply("🧹 Conversation memory for this channel has been cleared!")


@bot.command(name="faqs", aliases=["triggers", "autoreplies"])
async def list_faqs_command(ctx: commands.Context):
    if not faqs:
        await ctx.reply(f"No auto-replies set yet. Sudo users can add one with `{PREFIX}addfaq keyword | reply`.")
        return
    lines = [f"• **`{k}`** → {v[:80]}{'...' if len(v) > 80 else ''}" for k, v in faqs.items()]
    embed = create_embed(
        title="⚡ Active Auto-Reply Triggers",
        description="\n".join(lines),
        color=discord.Color.teal(),
    )
    await ctx.send(embed=embed)


@bot.command(name="addfaq")
@sudo_only()
async def add_faq_command(ctx: commands.Context, *, entry: str):
    if "|" not in entry:
        await ctx.reply(f"⚠️ Separate trigger and reply with `|`:\nExample: `{PREFIX}addfaq discord | Invite friends with discord.gg/example`")
        return
    trigger, reply_text = [part.strip() for part in entry.split("|", 1)]
    if not trigger or not reply_text:
        await ctx.reply("⚠️ Both trigger and reply must be non-empty.")
        return
    faqs[trigger.lower()] = reply_text
    save_faqs(faqs)
    await ctx.reply(embed=create_embed("✅ Auto-Reply Added", f"**Trigger:** `{trigger.lower()}`\n**Reply:** {reply_text}", discord.Color.green()))


@bot.command(name="removefaq", aliases=["delfaq"])
@sudo_only()
async def remove_faq_command(ctx: commands.Context, *, trigger: str):
    key = trigger.lower().strip()
    if key in faqs:
        del faqs[key]
        save_faqs(faqs)
        await ctx.reply(f"🗑️ Removed auto-reply trigger **`{key}`**.")
    else:
        await ctx.reply(f"❌ Trigger **`{key}`** was not found.")


@bot.command(name="ping", aliases=["status", "uptime"])
async def ping_command(ctx: commands.Context):
    uptime_str = str(datetime.timedelta(seconds=int(time.time() - START_TIME)))
    latency_ms = round(bot.latency * 1000)
    embed = create_embed(title="🏓 Pong! Bot Status", color=discord.Color.green())
    embed.add_field(name="API Latency", value=f"`{latency_ms} ms`", inline=True)
    embed.add_field(name="Uptime", value=f"`{uptime_str}`", inline=True)
    embed.add_field(name="AI Engine", value="✅ Enabled" if ai_client else "ℹ️ Off", inline=True)
    await ctx.send(embed=embed)


@bot.command(name="serverinfo")
async def server_info_command(ctx: commands.Context):
    guild = ctx.guild
    if not guild:
        return
    embed = create_embed(title=f"📊 Server Info: {guild.name}", color=discord.Color.gold())
    if guild.icon:
        embed.set_thumbnail(url=guild.icon.url)
    embed.add_field(name="Owner", value=str(guild.owner), inline=True)
    embed.add_field(name="Members", value=str(guild.member_count), inline=True)
    embed.add_field(name="Channels", value=str(len(guild.channels)), inline=True)
    await ctx.send(embed=embed)


@bot.command(name="userinfo", aliases=["whois"])
async def user_info_command(ctx: commands.Context, member: discord.Member = None):
    member = member or ctx.author
    roles = [role.mention for role in member.roles if role.name != "@everyone"]
    embed = create_embed(
        title=f"👤 User Info: {member.display_name}",
        color=member.color if member.color != discord.Color.default() else discord.Color.blurple(),
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.add_field(name="Username", value=str(member), inline=True)
    embed.add_field(name="User ID", value=str(member.id), inline=True)
    embed.add_field(name=f"Roles ({len(roles)})", value=" ".join(roles) if roles else "None", inline=False)
    await ctx.send(embed=embed)


@bot.command(name="clear", aliases=["purge"])
@sudo_only()
async def clear_command(ctx: commands.Context, amount: int = 5):
    if amount < 1 or amount > 100:
        await ctx.reply("⚠️ Please specify a number between `1` and `100`.")
        return
    deleted = await ctx.channel.purge(limit=amount + 1)
    msg = await ctx.send(f"🧹 Deleted `{len(deleted) - 1}` messages.")
    await asyncio.sleep(4)
    await msg.delete()


# =====================================================================
# 10. ENTRY POINT
# =====================================================================
if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise ValueError("❌ DISCORD_TOKEN is missing! Add it to your environment variables.")
    start_keep_alive()
    bot.run(DISCORD_TOKEN)
