"""
CERBERUS - Discord moderation bot (phase 1)
Features: bans/kicks/timeouts, message log with log numbers,
/log lookup, bad-link filter, spam + mass-mention blocking, mod-log channel.
Secrets (Replit > Secrets, or env vars):
  DISCORD_TOKEN         required
  MOD_LOG_CHANNEL_ID    optional, channel id for Cerberus reports
"""
import os
import re
import sqlite3
import time
from collections import defaultdict, deque
from datetime import timedelta

import discord
from discord import app_commands
from discord.ext import commands

TOKEN = os.environ["DISCORD_TOKEN"]
MOD_LOG_CHANNEL_ID = int(os.environ.get("MOD_LOG_CHANNEL_ID", "0"))
DB_PATH = "cerberus.db"

SPAM_LIMIT, SPAM_WINDOW = 5, 8      # 5 messages in 8 seconds
MENTION_LIMIT = 5                    # more than this many mentions = blocked

DEFAULT_BAD_DOMAINS = [
    "grabify.link", "iplogger.org", "iplogger.com", "2no.co", "yip.su",
    "discord-nitro.gift", "discordgift.site", "discord-gift.com",
    "steamcommunity.ru", "bit.do",
]

URL_RE = re.compile(r"(?:https?://|www\.)([^\s/<>\"']+)", re.IGNORECASE)

# ---------- database ----------
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.execute("""CREATE TABLE IF NOT EXISTS messages(
    log_no INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id INTEGER, author_id INTEGER, author_name TEXT,
    channel_id INTEGER, content TEXT, created_at INTEGER,
    deleted INTEGER DEFAULT 0, edited_to TEXT)""")
db.execute("CREATE TABLE IF NOT EXISTS bad_domains(domain TEXT PRIMARY KEY)")
for d in DEFAULT_BAD_DOMAINS:
    db.execute("INSERT OR IGNORE INTO bad_domains VALUES(?)", (d,))
db.commit()


def log_message(m: discord.Message) -> int:
    cur = db.execute(
        "INSERT INTO messages(message_id,author_id,author_name,channel_id,content,created_at)"
        " VALUES(?,?,?,?,?,?)",
        (m.id, m.author.id, str(m.author), m.channel.id, m.content, int(time.time())),
    )
    db.commit()
    return cur.lastrowid


def bad_domains() -> set:
    return {r[0] for r in db.execute("SELECT domain FROM bad_domains")}


def find_bad_link(text: str):
    blocked = bad_domains()
    for host in URL_RE.findall(text):
        host = host.lower().split(":")[0]
        for d in blocked:
            if host == d or host.endswith("." + d):
                return host
    return None


# ---------- bot setup ----------
intents = discord.Intents.default()
intents.message_content = True
intents.members = True
bot = commands.Bot(command_prefix="!", intents=intents)

recent = defaultdict(lambda: deque(maxlen=SPAM_LIMIT))


async def report(guild: discord.Guild, text: str):
    if not MOD_LOG_CHANNEL_ID:
        return
    ch = guild.get_channel(MOD_LOG_CHANNEL_ID)
    if ch:
        await ch.send(f"🐺 **Cerberus** | {text}")


@bot.event
async def on_ready():
    await bot.tree.sync()
    await bot.change_presence(activity=discord.Activity(
        type=discord.ActivityType.watching, name="the gates"))
    print(f"Cerberus awake as {bot.user}")


@bot.event
async def on_message(m: discord.Message):
    if m.author.bot or not m.guild:
        return
    log_no = log_message(m)
    is_mod = m.author.guild_permissions.manage_messages

    if not is_mod:
        # bad links
        host = find_bad_link(m.content)
        if host:
            await m.delete()
            await m.channel.send(
                f"{m.author.mention}, the three heads saw that link. It is forbidden.",
                delete_after=8)
            await report(m.guild, f"Bad link `{host}` from {m.author} (log #{log_no})")
            return

        # mass mentions
        if len(m.mentions) + len(m.role_mentions) > MENTION_LIMIT or m.mention_everyone:
            await m.delete()
            await punish_timeout(m.author, "Mass mentions")
            await report(m.guild, f"Mass mention by {m.author} (log #{log_no})")
            return

        # spam
        now = time.time()
        q = recent[m.author.id]
        q.append(now)
        if len(q) == SPAM_LIMIT and now - q[0] < SPAM_WINDOW:
            q.clear()
            await m.channel.send(
                f"{m.author.mention}, Cerberus is watching. Slow down, or face the gates.",
                delete_after=8)
            await report(m.guild, f"Spam warning to {m.author} (log #{log_no})")
            return

    await bot.process_commands(m)


async def punish_timeout(member: discord.Member, reason: str, minutes: int = 10):
    try:
        await member.timeout(timedelta(minutes=minutes), reason=f"Cerberus: {reason}")
    except discord.Forbidden:
        pass


@bot.event
async def on_message_delete(m: discord.Message):
    db.execute("UPDATE messages SET deleted=1 WHERE message_id=?", (m.id,))
    db.commit()


@bot.event
async def on_message_edit(before: discord.Message, after: discord.Message):
    if after.author.bot:
        return
    db.execute("UPDATE messages SET edited_to=? WHERE message_id=?",
               (after.content, after.id))
    db.commit()


# ---------- slash commands ----------
@bot.tree.command(name="ban", description="Cast a member out for good")
@app_commands.describe(member="Who to ban", reason="Why")
@app_commands.checks.has_permissions(ban_members=True)
async def ban(i: discord.Interaction, member: discord.Member, reason: str = "No reason given"):
    if member.top_role >= i.user.top_role and i.user.id != i.guild.owner_id:
        return await i.response.send_message("You can't ban someone of equal or higher rank.", ephemeral=True)
    await member.ban(reason=f"{i.user}: {reason}", delete_message_days=0)
    await i.response.send_message(f"🔥 {member} has been cast out. Reason: {reason}")
    await report(i.guild, f"{i.user} banned {member}: {reason}")


@bot.tree.command(name="unban", description="Unban by user ID")
@app_commands.checks.has_permissions(ban_members=True)
async def unban(i: discord.Interaction, user_id: str):
    user = await bot.fetch_user(int(user_id))
    await i.guild.unban(user)
    await i.response.send_message(f"{user} has been released.")
    await report(i.guild, f"{i.user} unbanned {user}")


@bot.tree.command(name="kick", description="Kick a member")
@app_commands.checks.has_permissions(kick_members=True)
async def kick(i: discord.Interaction, member: discord.Member, reason: str = "No reason given"):
    await member.kick(reason=f"{i.user}: {reason}")
    await i.response.send_message(f"{member} has been thrown out. Reason: {reason}")
    await report(i.guild, f"{i.user} kicked {member}: {reason}")


@bot.tree.command(name="timeout", description="Silence a member for a while")
@app_commands.describe(minutes="How long, in minutes")
@app_commands.checks.has_permissions(moderate_members=True)
async def timeout(i: discord.Interaction, member: discord.Member, minutes: int, reason: str = "No reason given"):
    await member.timeout(timedelta(minutes=minutes), reason=f"{i.user}: {reason}")
    await i.response.send_message(f"{member} is silenced for {minutes} min. Reason: {reason}")
    await report(i.guild, f"{i.user} timed out {member} for {minutes}m: {reason}")


@bot.tree.command(name="log", description="Look up a logged message by its log number")
@app_commands.checks.has_permissions(manage_messages=True)
async def log_lookup(i: discord.Interaction, number: int):
    r = db.execute("SELECT log_no,author_name,author_id,channel_id,content,created_at,deleted,edited_to"
                   " FROM messages WHERE log_no=?", (number,)).fetchone()
    if not r:
        return await i.response.send_message(f"No entry #{number}.", ephemeral=True)
    n, name, uid, cid, content, ts, deleted, edited = r
    e = discord.Embed(title=f"Log #{n}", description=content[:4000] or "*(no text)*",
                      color=0x8B0000)
    e.add_field(name="Author", value=f"{name} (`{uid}`)")
    e.add_field(name="Channel", value=f"<#{cid}>")
    e.add_field(name="Sent", value=f"<t:{ts}:F>", inline=False)
    if deleted:
        e.add_field(name="Status", value="Deleted", inline=False)
    if edited:
        e.add_field(name="Edited to", value=edited[:1000], inline=False)
    await i.response.send_message(embed=e, ephemeral=True)


@bot.tree.command(name="blockdomain", description="Add a domain to the bad-link list")
@app_commands.checks.has_permissions(manage_guild=True)
async def blockdomain(i: discord.Interaction, domain: str):
    domain = domain.lower().replace("https://", "").replace("http://", "").strip("/")
    db.execute("INSERT OR IGNORE INTO bad_domains VALUES(?)", (domain,))
    db.commit()
    await i.response.send_message(f"`{domain}` is now forbidden.", ephemeral=True)


@bot.tree.command(name="unblockdomain", description="Remove a domain from the bad-link list")
@app_commands.checks.has_permissions(manage_guild=True)
async def unblockdomain(i: discord.Interaction, domain: str):
    db.execute("DELETE FROM bad_domains WHERE domain=?", (domain.lower(),))
    db.commit()
    await i.response.send_message(f"`{domain}` removed.", ephemeral=True)


@bot.tree.command(name="blocklist", description="Show blocked domains")
@app_commands.checks.has_permissions(manage_guild=True)
async def blocklist(i: discord.Interaction):
    await i.response.send_message("\n".join(sorted(bad_domains()))[:1900] or "Empty.", ephemeral=True)


@bot.tree.error
async def on_error(i: discord.Interaction, err: app_commands.AppCommandError):
    if isinstance(err, app_commands.MissingPermissions):
        msg = "The gates do not open for you."
    else:
        msg = f"Something went wrong: {err}"
    if i.response.is_done():
        await i.followup.send(msg, ephemeral=True)
    else:
        await i.response.send_message(msg, ephemeral=True)


bot.run(TOKEN)
