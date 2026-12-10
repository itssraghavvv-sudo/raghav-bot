import os
import json
import time
import asyncio
import datetime
from threading import Thread

import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv
from flask import Flask
from groq import Groq

# =====================================================================
# 1. CONFIGURATION & INITIALIZATION
# =====================================================================
load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")

PREFIX = "!"
FAQ_FILE = "faqs.json"
START_TIME = time.time()

# Initialize Free Groq AI Client (optional - bot works without it too)
ai_client = Groq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None

# Store short conversation history per channel
channel_memory: dict[int, list[dict[str, str]]] = {}
MAX_MEMORY_TURNS = 6

# Track users currently using Copy Mode: {channel_id: set_of_user_ids}
copy_sessions: dict[int, set[int]] = {}

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.presences = True

bot = commands.Bot(
    command_prefix=PREFIX,
    intents=intents,
    help_command=None,  # Custom rich embed !help command
    case_insensitive=True,
)

# =====================================================================
# 2. KEEP-ALIVE WEB SERVER (FOR 24/7 CLOUD HOSTING)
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
# 3. FAQ & AUTO-REPLY STORAGE ENGINE
# =====================================================================
DEFAULT_FAQS = {
    "ip": "Our server IP is `play.example.com` (Version 1.21+).",
    "website": "Visit our official website at https://example.com",
    "rules": "Please read <#rules> and treat everyone with respect!",
    "support": "Need help? Use `!ask <your question>` or open a ticket in <#support>.",
    "hello": "Hey there! 👋 Ask me anything using `!ask <question>` or type `!help` to see all commands."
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
# 4. HELPER FUNCTIONS (EMBEDS & FREE AI ENGINE)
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


async def generate_ai_answer(channel_id: int, user_name: str, question: str) -> str:
    """Queries Groq's free-tier Llama model with short per-channel context."""
    if not ai_client:
        return (
            "ℹ️ **AI answers are currently turned off.**\n"
            "Type `!faqs` to see all automatic keyword replies, or an admin can add new ones with `!addfaq keyword | reply`."
        )

    history = channel_memory.setdefault(channel_id, [])
    messages = [
        {
            "role": "system",
            "content": (
                "You are a helpful, friendly Discord server assistant. "
                "Keep answers clear, accurate, and formatted cleanly using Discord Markdown. "
                "Stay under 1800 characters so your response fits in one Discord message."
            ),
        }
    ]

    for item in history[-(MAX_MEMORY_TURNS * 2):]:
        messages.append(item)

    messages.append({"role": "user", "content": f"{user_name}: {question}"})

    try:
        completion = await asyncio.to_thread(
            ai_client.chat.completions.create,
            model="llama-3.1-8b-instant",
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
        return f"❌ **AI Error:** Could not fetch a response right now (`{e}`)."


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
# 5. BOT EVENTS, COPY MODE & AUTO-REPLY LISTENER
# =====================================================================
@bot.event
async def on_ready():
    print("==========================================")
    print(f"✅ Logged in as: {bot.user} (ID: {bot.user.id})")
    print(f"✅ Command Prefix: {PREFIX}")
    print(f"✅ Connected to {len(bot.guilds)} server(s)")
    print("==========================================")
    if not rotate_status.is_running():
        rotate_status.start()


@tasks.loop(minutes=5)
async def rotate_status():
    statuses = [
        discord.Activity(type=discord.ActivityType.listening, name=f"{PREFIX}help | {PREFIX}ask"),
        discord.Activity(type=discord.ActivityType.watching, name=f"{len(bot.guilds)} servers"),
        discord.Game(name=f"{PREFIX}startcopy | {PREFIX}faqs"),
    ]
    current = statuses[int(time.time() // 300) % len(statuses)]
    await bot.change_presence(status=discord.Status.online, activity=current)


@bot.event
async def on_message(message: discord.Message):
    # Ignore messages from bots
    if message.author.bot:
        return

    content_clean = message.content.strip()
    content_lower = content_clean.lower()

    # Support "!stop copy" and "!start copy" with a space as well
    if content_lower == f"{PREFIX}stop copy":
        copy_sessions.get(message.channel.id, set()).discard(message.author.id)
        await message.reply("🛑 Stopped copying your messages!")
        return

    if content_lower == f"{PREFIX}start copy":
        copy_sessions.setdefault(message.channel.id, set()).add(message.author.id)
        await message.reply("🦜 **Copy Mode ON!** I will now repeat everything you type here. Type `!stopcopy` to stop.")
        return

    # 1. Process standard '!' commands first
    if message.content.startswith(PREFIX):
        await bot.process_commands(message)
        return

    # 2. Copy Mode: Repeat whatever the user sends if active in this channel
    active_copiers = copy_sessions.get(message.channel.id, set())
    if message.author.id in active_copiers:
        if message.content:
            # Prevent @everyone / @here abuse while copying
            safe_mentions = discord.AllowedMentions(everyone=False, roles=False, users=True)
            await message.channel.send(message.content, allowed_mentions=safe_mentions)
        elif message.attachments:
            for attachment in message.attachments:
                await message.channel.send(attachment.url)
        return

    # 3. Respond if someone mentions (@Bot) directly with a question
    if bot.user and bot.user in message.mentions:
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

    # 4. Smart Auto-Reply Scanner (checks saved FAQ triggers)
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
    if isinstance(error, commands.CommandNotFound):
        raw_text = ctx.message.content[len(PREFIX):].strip()
        if raw_text.endswith("?") and len(raw_text) > 3:
            async with ctx.typing():
                answer = await generate_ai_answer(ctx.channel.id, ctx.author.display_name, raw_text)
                for chunk in split_message(answer):
                    await ctx.reply(chunk, mention_author=False)
            return
        await ctx.reply(
            f"❓ Unknown command. Type `{PREFIX}help` to see all commands.",
            delete_after=10,
        )
    elif isinstance(error, commands.MissingRequiredArgument):
        await ctx.reply(f"⚠️ Missing argument! Check `{PREFIX}help` for proper usage.")
    elif isinstance(error, commands.MissingPermissions):
        await ctx.reply("🚫 You don't have permission to use that command.")
    else:
        await ctx.reply(f"⚠️ An error occurred: `{error}`")


# =====================================================================
# 6. BOT COMMANDS
# =====================================================================
@bot.command(name="help", aliases=["commands", "h"])
async def help_command(ctx: commands.Context):
    """Shows all available commands in an organized menu."""
    embed = create_embed(
        title="🤖 All Bot Commands",
        description=(
            f"**Prefix:** `{PREFIX}`\n"
            f"Ask questions anytime with `{PREFIX}ask`, mention me (`@{bot.user.name}`), "
            f"or turn on Copy Mode so I repeat your messages!"
        ),
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name="🦜 Copy / Mimic Commands",
        value=(
            f"`{PREFIX}startcopy` — Make the bot repeat everything you chat in this channel\n"
            f"`{PREFIX}stopcopy` (or `{PREFIX}stop copy`) — Stop repeating your messages"
        ),
        inline=False,
    )
    embed.add_field(
        name="🧠 Q&A & AI Commands",
        value=(
            f"`{PREFIX}ask <question>` — Ask any question and get a smart answer\n"
            f"`{PREFIX}resetai` — Clear the bot's conversation memory in this channel\n"
            f"`@Mention <question>` — Mention the bot directly to chat"
        ),
        inline=False,
    )
    embed.add_field(
        name="⚡ Auto-Reply & FAQ Commands",
        value=(
            f"`{PREFIX}faqs` — List all automatic keyword triggers\n"
            f"`{PREFIX}addfaq <keyword> | <reply>` — Add a new auto-reply *(Admin)*\n"
            f"`{PREFIX}removefaq <keyword>` — Delete an auto-reply *(Admin)*"
        ),
        inline=False,
    )
    embed.add_field(
        name="🛠️ Utility & Moderation",
        value=(
            f"`{PREFIX}help` — Show this command list\n"
            f"`{PREFIX}ping` — Check bot latency, uptime & AI status\n"
            f"`{PREFIX}serverinfo` — View details about this Discord server\n"
            f"`{PREFIX}userinfo [@user]` — View profile details of a member\n"
            f"`{PREFIX}clear <amount>` — Bulk delete messages *(Manage Messages)*"
        ),
        inline=False,
    )
    await ctx.send(embed=embed)


@bot.command(name="startcopy", aliases=["copy", "mimic"])
async def start_copy_command(ctx: commands.Context):
    """Starts repeating every message sent by the user in this channel."""
    copy_sessions.setdefault(ctx.channel.id, set()).add(ctx.author.id)
    await ctx.reply("🦜 **Copy Mode ON!** I will now repeat everything you type here. Type `!stopcopy` to stop.")


@bot.command(name="stopcopy", aliases=["uncopy", "stopmimic"])
async def stop_copy_command(ctx: commands.Context):
    """Stops repeating messages for the user in this channel."""
    active_copiers = copy_sessions.get(ctx.channel.id, set())
    if ctx.author.id in active_copiers:
        active_copiers.discard(ctx.author.id)
        await ctx.reply("🛑 Stopped copying your messages!")
    else:
        await ctx.reply("ℹ️ Copy Mode wasn't active for you here. Type `!startcopy` to turn it on.")


@bot.command(name="ask", aliases=["q", "question", "ai"])
@commands.cooldown(1, 3, commands.BucketType.user)
async def ask_command(ctx: commands.Context, *, question: str):
    """Answers any question asked by a user."""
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
    """Clears the AI conversation memory for the current channel."""
    channel_memory.pop(ctx.channel.id, None)
    await ctx.reply("🧹 Conversation memory for this channel has been cleared!")


@bot.command(name="faqs", aliases=["triggers", "autoreplies"])
async def list_faqs_command(ctx: commands.Context):
    """Lists all configured auto-reply triggers."""
    if not faqs:
        await ctx.reply(f"No auto-replies set yet. Admins can add one with `{PREFIX}addfaq keyword | reply`.")
        return

    lines = [f"• **`{k}`** → {v[:80]}{'...' if len(v) > 80 else ''}" for k, v in faqs.items()]
    embed = create_embed(
        title="⚡ Active Auto-Reply Triggers",
        description="\n".join(lines),
        color=discord.Color.teal(),
    )
    await ctx.send(embed=embed)


@bot.command(name="addfaq")
@commands.has_permissions(manage_guild=True)
async def add_faq_command(ctx: commands.Context, *, entry: str):
    """Adds a new auto-reply. Usage: !addfaq keyword | Your reply message here"""
    if "|" not in entry:
        await ctx.reply(f"⚠️ Format error! Separate the trigger and reply with `|`:\nExample: `{PREFIX}addfaq discord | Invite your friends with discord.gg/example`")
        return

    trigger, reply_text = [part.strip() for part in entry.split("|", 1)]
    if not trigger or not reply_text:
        await ctx.reply("⚠️ Both the trigger keyword and reply text must be non-empty.")
        return

    faqs[trigger.lower()] = reply_text
    save_faqs(faqs)

    embed = create_embed(
        title="✅ Auto-Reply Added",
        description=f"**Trigger:** `{trigger.lower()}`\n**Reply:** {reply_text}",
        color=discord.Color.green(),
    )
    await ctx.reply(embed=embed)


@bot.command(name="removefaq", aliases=["delfaq"])
@commands.has_permissions(manage_guild=True)
async def remove_faq_command(ctx: commands.Context, *, trigger: str):
    """Removes an existing auto-reply trigger."""
    key = trigger.lower().strip()
    if key in faqs:
        del faqs[key]
        save_faqs(faqs)
        await ctx.reply(f"🗑️ Removed auto-reply trigger **`{key}`**.")
    else:
        await ctx.reply(f"❌ Trigger **`{key}`** was not found. Use `{PREFIX}faqs` to see all triggers.")


@bot.command(name="ping", aliases=["status", "uptime"])
async def ping_command(ctx: commands.Context):
    """Shows bot latency, uptime, and AI status."""
    uptime_seconds = int(time.time() - START_TIME)
    uptime_str = str(datetime.timedelta(seconds=uptime_seconds))
    latency_ms = round(bot.latency * 1000)

    embed = create_embed(
        title="🏓 Pong! Bot Status",
        color=discord.Color.green(),
    )
    embed.add_field(name="API Latency", value=f"`{latency_ms} ms`", inline=True)
    embed.add_field(name="Uptime", value=f"`{uptime_str}`", inline=True)
    embed.add_field(name="AI Engine", value="✅ Enabled" if ai_client else "ℹ️ Off (FAQ Mode)", inline=True)
    await ctx.send(embed=embed)


@bot.command(name="serverinfo")
async def server_info_command(ctx: commands.Context):
    """Displays information about the current server."""
    guild = ctx.guild
    if not guild:
        return
    embed = create_embed(
        title=f"📊 Server Info: {guild.name}",
        color=discord.Color.gold(),
    )
    if guild.icon:
        embed.set_thumbnail(url=guild.icon.url)
    embed.add_field(name="Owner", value=str(guild.owner), inline=True)
    embed.add_field(name="Members", value=str(guild.member_count), inline=True)
    embed.add_field(name="Channels", value=str(len(guild.channels)), inline=True)
    embed.add_field(name="Roles", value=str(len(guild.roles)), inline=True)
    embed.add_field(name="Created On", value=guild.created_at.strftime("%Y-%m-%d"), inline=True)
    await ctx.send(embed=embed)


@bot.command(name="userinfo", aliases=["whois"])
async def user_info_command(ctx: commands.Context, member: discord.Member = None):
    """Displays information about a user."""
    member = member or ctx.author
    roles = [role.mention for role in member.roles if role.name != "@everyone"]
    embed = create_embed(
        title=f"👤 User Info: {member.display_name}",
        color=member.color if member.color != discord.Color.default() else discord.Color.blurple(),
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.add_field(name="Username", value=str(member), inline=True)
    embed.add_field(name="User ID", value=str(member.id), inline=True)
    embed.add_field(name="Joined Server", value=member.joined_at.strftime("%Y-%m-%d") if member.joined_at else "Unknown", inline=True)
    embed.add_field(name="Account Created", value=member.created_at.strftime("%Y-%m-%d"), inline=True)
    embed.add_field(name=f"Roles ({len(roles)})", value=" ".join(roles) if roles else "None", inline=False)
    await ctx.send(embed=embed)


@bot.command(name="clear", aliases=["purge"])
@commands.has_permissions(manage_messages=True)
async def clear_command(ctx: commands.Context, amount: int = 5):
    """Deletes a specified number of messages."""
    if amount < 1 or amount > 100:
        await ctx.reply("⚠️ Please specify a number between `1` and `100`.")
        return
    deleted = await ctx.channel.purge(limit=amount + 1)
    msg = await ctx.send(f"🧹 Deleted `{len(deleted) - 1}` messages.")
    await asyncio.sleep(4)
    await msg.delete()


# =====================================================================
# 7. ENTRY POINT
# =====================================================================
if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise ValueError("❌ DISCORD_TOKEN is missing! Add it to your environment variables.")
    start_keep_alive()
    bot.run(DISCORD_TOKEN)
