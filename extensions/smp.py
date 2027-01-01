"""Minecraft SMP channels, automatic announcements, whitelist and cleanup of the retired tier system."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import aiohttp
import discord
from aiohttp import web
from discord.ext import commands

log = logging.getLogger("pvpclub-empire.smp")

UNKNOWN_IP = "???"
SMP_CATEGORY = "⛏️ | MINECRAFT SMP"
# key, Discord name, read-only for members
SMP_TEXT_CHANNELS = (
    ("announcements", "『🔔』 smp-announcements", True),
    ("info", "『📖』 smp-info", True),
    ("calendar", "『🗓️』 smp-calendar", True),
    ("ip", "『🌐』 smp-ip", True),
    ("whitelist", "『📝』 smp-whitelist", False),
    ("leaderboard", "『🏆』 smp-leaderboard", True),
    ("chat", "『💬』 smp-chat", False),
    ("media", "『📸』 smp-media", False),
)
INFO_FILE = Path(__file__).with_name("smp_info.json")
SMP_ZONE = "Europe/Amsterdam"
SMP_VOICE_CHANNEL = "『🔊』 SMP Voice"
ADMIN_ABUSE_CHANNELS = {"aaa", "antiadminabuse"}
PING_ROLE_NAME = "SMP Ping"
EVENT_ROLE_NAME = "SMP Event Ping"
USERNAME = re.compile(r"[A-Za-z0-9_]{3,16}")
MAX_CLOCK_SKEW = 300
CHAT_LIMIT = 256
SERVER_ADDRESS = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b(?::\d{1,5})?|\b[\w-]+\.serverprism\.online\b(?::\d{1,5})?", re.I)
WAITING, ADDED, FAILED = "⏳", "✅", "❌"

TIER_ROLE_NAMES = {f"{prefix}{number}".casefold() for prefix in ("HT", "LT") for number in range(1, 6)}
TESTER_MODES = (
    "Spear Mace", "Sword", "Axe", "UHC", "Elytra", "Creeper", "Diamond SMP",
    "Mace", "SMP", "Vanilla", "Cart",
)
TIER_ROLE_NAMES |= {f"{mode} Tester".casefold() for mode in TESTER_MODES} | {"matchmaking ping"}
TIER_CATEGORIES = {"pvpclubtiers", "inglotiers"}
TIER_SESSION_CATEGORIES = {"test sessions"}
TIER_LOG_CATEGORIES = {"pvpclubtiers logs", "inglotiers logs"}
# Only matched inside the tier categories, never elsewhere in the server.
TIER_CHANNEL_NAMES = {
    "queues", "test-queues", "request-test", "results", "tier-activity", "tier-info",
    "tier-leaderboard", "matchmaking", "ticket-logs",
}
TIER_CHANNEL_SETTINGS = (
    "test_queue_channel_id", "test_request_channel_id", "results_channel_id",
    "activity_channel_id", "leaderboard_channel_id", "logs_channel_id",
    "matchmaking_channel_id", "tier_info_channel_id",
)
KEPT_CATEGORY_NAME = "🎮 | GAMES"


def plain_name(value: str) -> str:
    """Strip the server's decorative prefixes: '『🌐』 smp-ip' -> 'smp-ip'."""
    value = re.sub(r"^『[^』]*』\s*", "", value.strip())
    value = re.sub(r"^[^│|]+[│|]\s*", "", value)
    value = re.sub(r"^[^a-zA-Z0-9]+", "", value)
    return value.strip().casefold()


def channel_key(value: str) -> str:
    return re.sub(r"\s+", "-", plain_name(value))


def find_tier_items(guild: discord.Guild, config: dict):
    """Return (channels, categories, roles, kept) belonging to the old tier system."""
    configured = set()
    for key in TIER_CHANNEL_SETTINGS:
        try:
            configured.add(int(config.get(key) or 0))
        except (TypeError, ValueError):
            continue
    trivia_id = config.get("trivia_channel_id")

    def protected(channel) -> bool:
        return channel.id == trivia_id or channel_key(channel.name) in ADMIN_ABUSE_CHANNELS | {"trivia"}

    categories = [c for c in guild.categories
                  if plain_name(c.name) in TIER_CATEGORIES | TIER_SESSION_CATEGORIES | TIER_LOG_CATEGORIES]
    channels, kept = [], []
    for channel in guild.channels:
        if isinstance(channel, discord.CategoryChannel):
            continue
        parent = plain_name(channel.category.name) if channel.category else ""
        in_tier_category = parent in TIER_CATEGORIES | TIER_LOG_CATEGORIES
        is_target = (
            channel.id in configured
            or parent in TIER_SESSION_CATEGORIES
            or (in_tier_category and channel_key(channel.name) in TIER_CHANNEL_NAMES)
        )
        if is_target and not protected(channel):
            channels.append(channel)
        elif in_tier_category or parent in TIER_SESSION_CATEGORIES:
            kept.append(channel)
    roles = [r for r in guild.roles if r.name.casefold() in TIER_ROLE_NAMES and not r.managed]
    return channels, categories, roles, kept


def chunk_lines(lines: list[str], limit: int = 1900) -> list[str]:
    pages, current = [], ""
    for line in lines:
        if current and len(current) + len(line) + 1 > limit:
            pages.append(current)
            current = ""
        current += line + "\n"
    if current:
        pages.append(current)
    return pages


def sign(secret: str, prefix: str, body: str) -> str:
    """Signature shared with the Minecraft plugin; the prefix is a timestamp or nonce."""
    return hmac.new(secret.encode(), f"{prefix}\n{body}".encode(), hashlib.sha256).hexdigest()


def announcement_text(event: dict) -> tuple[str, str] | None:
    """Title and text for an event sent by the Minecraft plugin, or None if it is unknown."""
    kind = event.get("type")
    name = discord.utils.escape_markdown(str(event.get("name") or "")[:60])
    at = event.get("at")
    when = f"<t:{int(at) // 1000}:F> (<t:{int(at) // 1000}:R>)" if isinstance(at, (int, float)) and at > 0 else "soon"
    if kind == "start":
        lines = ["The SMP has officially started. Get in there!"]
        for label, key in (("Nether", "nether_at"), ("End", "end_at")):
            value = event.get(key)
            if isinstance(value, (int, float)) and value > 0:
                lines.append(f"**{label} opens:** <t:{int(value) // 1000}:F> (<t:{int(value) // 1000}:R>)")
        return "🚀 The SMP has started!", "\n".join(lines)
    if kind == "dimension_soon":
        return f"⏰ The {name} opens soon", f"The **{name}** opens {when}."
    if kind == "dimension_open":
        return f"{'🔥' if name == 'Nether' else '🐉'} The {name} is open!", f"You can now enter the **{name}**."
    if kind == "boss_soon":
        return "⚔️ Boss fight coming up", f"**{name or 'A boss'}** arrives {when}. Get your gear ready!"
    if kind == "boss_open":
        return "🌀 The boss rift is open!", f"**{name or 'A boss'}** is waiting. The coordinates are in the in-game chat."
    if kind == "event_soon":
        return "⏳ A random event starts soon", f"It starts {when}. Join now: everyone online takes part automatically."
    if kind == "event":
        return f"🎉 Event started: {name}", f"**{name}** is running right now. Details are in the in-game chat."
    return None


def hide_address(text: str, config: dict) -> str:
    """Mask server addresses in linked chat for as long as the IP isn't public."""
    return text if config.get("ip", UNKNOWN_IP) != UNKNOWN_IP else SERVER_ADDRESS.sub("[hidden]", text)


def chat_line(item: dict, config: dict) -> tuple[str, str | None, str] | None:
    """(player, uuid or None, text) for something that happened in-game. Only chat carries a uuid."""
    name, text = str(item.get("name") or ""), str(item.get("text") or "")
    if not USERNAME.fullmatch(name):
        return None
    text = discord.utils.escape_markdown(hide_address(" ".join(text.split()), config)[:CHAT_LIMIT])
    safe = discord.utils.escape_markdown(name)
    kind = item.get("kind")
    if kind == "chat":
        uuid = str(item.get("uuid") or "").replace("-", "")
        return (name, uuid, text) if text and re.fullmatch(r"[0-9a-f]{32}", uuid) else None
    if kind == "join":
        return name, None, f"🟢 **{safe}** joined the server"
    if kind == "quit":
        return name, None, f"🔴 **{safe}** left the server"
    if kind == "bounty" and text:
        return name, None, f"🎯 **{text}**"
    if kind == "death" and text:
        return name, None, f"💀 {text}"
    if kind == "advancement" and text:
        return name, None, f"🏆 {text}"
    return None


def leaderboard_embed(board: dict) -> discord.Embed:
    """The leaderboard message. Values arrive already formatted by the plugin."""
    embed = discord.Embed(title="🏆 SMP leaderboard", colour=discord.Colour(0x57D69A))
    for key, title in (("kills", "⚔️ Most kills"), ("playtime", "⏱️ Most playtime"),
                       ("wanted", "🎯 Most wanted"), ("hunters", "💎 Best bounty hunters")):
        lines = []
        for row in list(board.get(key) or [])[:10]:
            if isinstance(row, dict):
                place = ("🥇", "🥈", "🥉")[len(lines)] if len(lines) < 3 else f"`{len(lines) + 1}.`"
                name = discord.utils.escape_markdown(str(row.get("name"))[:16])
                lines.append(f"{place} **{name}** · {str(row.get('value'))[:20]}")
        embed.add_field(name=title, value="\n".join(lines) or "Nobody yet", inline=True)
        if key == "playtime":
            embed.add_field(name="\u200b", value="\u200b", inline=False)
    embed.set_footer(text="Bounties are in diamonds. Updated every 5 minutes while the server is online.")
    return embed


def stamp(ms: float, style: str = "F") -> str:
    return f"<t:{int(ms) // 1000}:{style}>"


def start_text(config: dict) -> str:
    """The start line of the guide."""
    started = (config.get("calendar") or {}).get("started_at")
    if started:
        return f"the SMP started {stamp(started)}. Jump in!"
    look = "You can already join and look around spawn."
    if config.get("start_planned"):
        return f"{stamp(config['start_planned'])} ({stamp(config['start_planned'], 'R')}). {look}"
    return f"the date is coming soon in {{announcements}}. {look}"


def calendar_embed(config: dict) -> discord.Embed:
    """What happens when. Discord shows every time in the reader's own timezone."""
    data = config.get("calendar") or {}
    started = data.get("started_at") or 0
    start = started or config.get("start_planned") or 0
    embed = discord.Embed(title="🗓️ SMP calendar", colour=discord.Colour(0x22D3EE))

    def moment(ms: float) -> str:
        return f"{stamp(ms)}\n{stamp(ms, 'R')}"

    if started:
        embed.description = f"🚀 The SMP started {stamp(started)}."
    elif start:
        embed.description = f"🚀 **The SMP starts {stamp(start)}** ({stamp(start, 'R')})."
    else:
        embed.description = "🚀 **The start date is coming soon.** Everything below counts from the start."
    for key, title, default in (("nether", "🔥 Nether opens", 2), ("end", "🐉 End opens", 6)):
        after = data.get(f"{key}_after", default * 86400000)
        if data.get(f"{key}_open"):
            text = "**Open now**"
        elif start:
            text = moment(start + after)
        else:
            text = f"{after / 3600000:g} hours after the start"
        embed.add_field(name=title, value=text, inline=True)

    boss_time = data.get("boss_time", "21:00" if not data else None)
    if data.get("bosses"):
        lines = [f"{stamp(b['at'])} · **{discord.utils.escape_markdown(str(b['name'])[:60])}**" for b in data["bosses"][:7]]
        embed.add_field(name="⚔️ Daily bosses", value="\n".join(lines), inline=False)
    elif boss_time:
        hour, minute = (int(x) for x in str(boss_time).split(":")[:2])
        example = datetime.now(ZoneInfo(str(data.get("zone") or SMP_ZONE))).replace(hour=hour, minute=minute, second=0, microsecond=0)
        embed.add_field(name="⚔️ Daily boss", value=f"Every day at {stamp(example.timestamp() * 1000, 't')}, from the start", inline=False)

    every = data.get("event_every", 180 if not data else None)
    if every:
        players = data.get("event_players", 3)
        text = f"Every {every / 60:g} hours, with at least {players} players online"
        if started and data.get("event_at"):
            text = f"Next one: {stamp(data['event_at'])} ({stamp(data['event_at'], 'R')})\n{text}"
        elif started:
            text = f"Next one: as soon as {players} players are online\n{text}"
        embed.add_field(name="🎉 Random events", value=text, inline=False)
    if data.get("week_at"):
        embed.add_field(name="🏆 Star of the Week", value=f"The winners get their rewards {stamp(data['week_at'])}", inline=False)
    embed.set_footer(text="All times are in your own timezone. This updates by itself.")
    return embed


def info_messages(config: dict) -> list[list[discord.Embed]]:
    """The smp-info guide: a list of messages, each a list of embeds. {ip} etc. become channel links."""
    def fill(text: str) -> str:
        text = text.replace("{start}", start_text(config))
        for key, name, _ in SMP_TEXT_CHANNELS:
            channel_id = config.get(f"{key}_channel_id")
            text = text.replace("{" + key + "}", f"<#{channel_id}>" if channel_id else f"**{channel_key(name)}**")
        return text

    return [[discord.Embed(title=part["title"], description=fill("\n".join(part["text"])),
                           colour=discord.Colour(int(part["colour"], 16))) for part in message]
            for message in json.loads(INFO_FILE.read_text(encoding="utf-8"))]


def skip_sync_access_log(record: logging.LogRecord) -> bool:
    """The plugin calls every two seconds; only log the calls that fail."""
    line = record.getMessage()
    return not ("/smp/sync" in line and '" 200 ' in line)


class PingRoleView(discord.ui.View):
    """Persistent button on every announcement, so the role can be claimed from any of them."""

    def __init__(self, cog: "SMPCog"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Get / remove SMP pings", emoji="🔔", style=discord.ButtonStyle.primary, custom_id="smp:ping-role")
    async def toggle(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.switch(interaction, "ping_role_id", PING_ROLE_NAME, "SMP announcements")

    @discord.ui.button(label="Get / remove event pings", emoji="🎉", style=discord.ButtonStyle.secondary, custom_id="smp:event-role")
    async def toggle_events(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.switch(interaction, "event_role_id", EVENT_ROLE_NAME, "random events, 10 minutes before they start")

    async def switch(self, interaction: discord.Interaction, key: str, name: str, what: str):
        guild, member = interaction.guild, interaction.user
        role = guild.get_role(int(self.cog.smp_config(guild.id).get(key) or 0)) if guild else None
        if role is None or not isinstance(member, discord.Member):
            await interaction.response.send_message(f"The {name} role isn't set up yet.", ephemeral=True)
            return
        try:
            if role in member.roles:
                await member.remove_roles(role, reason="SMP ping button")
                text = f"You won't be pinged for {what} anymore."
            else:
                await member.add_roles(role, reason="SMP ping button")
                text = f"You'll now be pinged for {what}."
        except discord.HTTPException:
            text = f"I couldn't change your role. Staff need to move my role above the {name} role."
        await interaction.response.send_message(text, ephemeral=True)


class RemoveTiersView(discord.ui.View):
    def __init__(self, cog: "SMPCog", owner_id: int, channel_ids: list[int], category_ids: list[int], role_ids: list[int]):
        super().__init__(timeout=180)
        self.cog = cog
        self.owner_id = owner_id
        self.channel_ids = channel_ids
        self.category_ids = category_ids
        self.role_ids = role_ids

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message("Only the person who ran the command can use these buttons.", ephemeral=True)
        return False

    @discord.ui.button(label="Delete all of these", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="Deleting the tier system…", view=None)
        result = await self.cog.delete_tier_items(
            interaction.guild, self.channel_ids, self.category_ids, self.role_ids, interaction.user)
        for page in chunk_lines(result):
            await interaction.channel.send(page, allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="Cancelled. Nothing was deleted.", view=None)


class SMPCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.setup_lock = asyncio.Lock()
        self.sync_lock = asyncio.Lock()
        self.last_sync: dict[int, dict] = {}
        self.to_game: dict[int, deque] = {}
        self.seen_chat: dict[int, deque] = {}
        self.from_game: asyncio.Queue = asyncio.Queue(maxsize=300)
        self.webhooks: dict[int, discord.Webhook] = {}
        self.chat_task: asyncio.Task | None = None
        self.status_task: asyncio.Task | None = None
        self.shown_status: str | None = None
        self.stats_wanted: dict[int, set[str]] = {}
        self.stats_waiting: dict[tuple[int, str], asyncio.Future] = {}
        self.boards: dict[int, dict] = {}
        self.board_busy: set[int] = set()
        self.info_lock = asyncio.Lock()
        self.calendar_lock = asyncio.Lock()

    async def cog_load(self):
        self.bot.add_view(PingRoleView(self))
        logging.getLogger("aiohttp.access").addFilter(skip_sync_access_log)
        self.chat_task = asyncio.create_task(self.post_game_chat())
        self.status_task = asyncio.create_task(self.keep_status())

    async def cog_unload(self):
        logging.getLogger("aiohttp.access").removeFilter(skip_sync_access_log)
        for task in (self.chat_task, self.status_task):
            if task:
                task.cancel()

    def smp_config(self, guild_id: int) -> dict:
        return self.bot.store.data.setdefault("smp_config", {}).setdefault(str(guild_id), {})

    async def update_ip_panel(self, guild: discord.Guild) -> discord.Message | None:
        config = self.smp_config(guild.id)
        channel = guild.get_channel(int(config.get("ip_channel_id") or 0))
        if not isinstance(channel, discord.TextChannel):
            return None
        ip = config.get("ip") or UNKNOWN_IP
        panel = discord.Embed(title="⛏️ Minecraft SMP", colour=discord.Colour(0x57D69A))
        panel.add_field(name="Server IP", value=f"`{ip}`", inline=False)
        if ip == UNKNOWN_IP:
            panel.set_footer(text="The IP will be posted here soon.")
        message_id = config.get("ip_message_id")
        if message_id:
            try:
                message = await channel.fetch_message(int(message_id))
                return await message.edit(embed=panel)
            except discord.NotFound:
                pass
        message = await channel.send(embed=panel)
        config["ip_message_id"] = message.id
        await self.bot.store.save()
        return message

    @commands.command(name="smpsetup")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @commands.bot_has_guild_permissions(manage_channels=True, manage_roles=True)
    async def smpsetup(self, ctx: commands.Context):
        """Create the SMP category and channels, and move the existing antiadminabuse channel into it."""
        async with self.setup_lock:
            guild = ctx.guild
            reason = f"SMP setup by {ctx.author}"
            config = self.smp_config(guild.id)
            category = guild.get_channel(int(config.get("category_id") or 0))
            if not isinstance(category, discord.CategoryChannel):
                wanted = plain_name(SMP_CATEGORY)
                category = next((c for c in guild.categories if plain_name(c.name) == wanted), None)
            if category is None:
                category = await guild.create_category(SMP_CATEGORY, reason=reason)
            config["category_id"] = category.id

            lines = []
            role = guild.get_role(int(config.get("ping_role_id") or 0)) or discord.utils.get(guild.roles, name=PING_ROLE_NAME)
            if role is None:
                role = await guild.create_role(name=PING_ROLE_NAME, colour=discord.Colour(0x57D69A), reason=reason)
            config["ping_role_id"] = role.id
            await self.ensure_event_role(guild)
            for key, name, read_only in SMP_TEXT_CHANNELS:
                channel = next((c for c in category.text_channels if channel_key(c.name) == channel_key(name)), None)
                if channel is None:
                    overwrites = self.read_only_overwrites(guild, category) if read_only else dict(category.overwrites)
                    channel = await guild.create_text_channel(
                        name, category=category, overwrites=overwrites, reason=reason,
                        slowmode_delay=5 if key == "whitelist" else 0)
                config[f"{key}_channel_id"] = channel.id
                lines.append(f"• {channel.mention}")

            voice = next((c for c in category.voice_channels if channel_key(c.name) == channel_key(SMP_VOICE_CHANNEL)), None)
            if voice is None:
                voice = await guild.create_voice_channel(SMP_VOICE_CHANNEL, category=category, reason=reason)
            lines.append(f"• {voice.mention}")

            matches = [c for c in guild.channels
                       if not isinstance(c, discord.CategoryChannel) and channel_key(c.name) in ADMIN_ABUSE_CHANNELS]
            if len(matches) == 1:
                if matches[0].category_id != category.id:
                    # Keeps the channel's own permissions, messages and name.
                    await matches[0].edit(category=category, reason=reason)
                lines.append(f"• {matches[0].mention} (existing anti admin abuse channel)")
            elif matches:
                lines.append("⚠️ I found more than one `antiadminabuse` channel, so I moved none of them: "
                             + ", ".join(c.mention for c in matches))
            else:
                lines.append("⚠️ I couldn't find a channel named `antiadminabuse`. Check its name and that I can see it, then run this again.")

            announcements = guild.get_channel(config["announcements_channel_id"])
            if not config.get("announcements_intro_id"):
                intro = await announcements.send(embed=discord.Embed(
                    title="🔔 SMP announcements",
                    description="The SMP start, the Nether and End opening, boss fights and events are posted here "
                                "automatically.\nPress a button to get pinged: for all of it, or 10 minutes before each random event.",
                    colour=discord.Colour(0x57D69A)), view=PingRoleView(self))
                config["announcements_intro_id"] = intro.id
            if not config.get("whitelist_intro_id"):
                intro = await guild.get_channel(config["whitelist_channel_id"]).send(embed=discord.Embed(
                    title="📝 Get whitelisted",
                    description="Type your **Minecraft Java username** in this channel, nothing else.\n"
                                f"{WAITING} = waiting for the server, {ADDED} = you're whitelisted, {FAILED} = it didn't work.\n\n"
                                "You get one username. Sending another one replaces it.",
                    colour=discord.Colour(0x57D69A)))
                config["whitelist_intro_id"] = intro.id
            if not (role.mentionable or announcements.permissions_for(guild.me).mention_everyone):
                lines.append(f"⚠️ Give me the *Mention Everyone* permission, otherwise {role.mention} doesn't actually ping people.")
            if role >= guild.me.top_role:
                lines.append(f"⚠️ Move my role above {role.mention}, otherwise I can't hand it out.")

            await self.bot.store.save()
            await self.update_ip_panel(guild)
            await self.update_calendar(guild)
            await self.update_info(guild)
            ip = config.get("ip") or UNKNOWN_IP
            await ctx.reply(f"✅ **{category.name}** is ready.\n" + "\n".join(lines)
                            + f"\nIP shown to members: `{ip}`. When you want it public, use `?smpip <ip>`."
                            + ("" if config.get("secret") else "\nNext, connect the Minecraft server with `?smplink`."),
                            mention_author=False, allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="smpip")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def smpip(self, ctx: commands.Context, ip: str):
        """Set the SMP server IP shown in the smp-ip channel."""
        if ip != UNKNOWN_IP and not re.fullmatch(r"[A-Za-z0-9.-]{3,253}(:\d{1,5})?", ip):
            await ctx.reply("That doesn't look like a server IP. Example: `?smpip play.example.com`", mention_author=False)
            return
        self.smp_config(ctx.guild.id)["ip"] = ip
        await self.bot.store.save()
        message = await self.update_ip_panel(ctx.guild)
        where = f" and updated in {message.channel.mention}" if message else ". Run `?smpsetup` to create the channels"
        await ctx.reply(f"✅ SMP IP saved as `{ip}`{where}.", mention_author=False)

    @commands.command(name="smpdate")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def smpdate(self, ctx: commands.Context, *, when: str = ""):
        """Show the planned start in smp-calendar and smp-info: ?smpdate 2027-01-08 17:00, or ?smpdate off."""
        config = self.smp_config(ctx.guild.id)
        if when.strip().casefold() == "off":
            config.pop("start_planned", None)
            text = "✅ The calendar says the start date is coming soon again."
        else:
            try:
                date = datetime.strptime(" ".join(when.split()), "%Y-%m-%d %H:%M").replace(tzinfo=ZoneInfo(SMP_ZONE))
            except ValueError:
                await ctx.reply("Use `?smpdate 2027-01-08 17:00` (Amsterdam time) or `?smpdate off`.", mention_author=False)
                return
            if date.timestamp() < time.time():
                await ctx.reply("That moment has already passed.", mention_author=False)
                return
            planned = config["start_planned"] = int(date.timestamp() * 1000)
            text = (f"✅ The calendar now shows the start on {stamp(planned)}. This only shows the date: "
                    "the SMP opens when you run `/smpstart` in the game.")
        if (config.get("calendar") or {}).get("started_at"):
            text += "\n⚠️ The SMP has already started, so this only shows after `/smpnotstart`."
        await self.bot.store.save()
        await ctx.reply(text, mention_author=False)
        await self.refresh_dates(ctx.guild)

    # --- Connection with the Minecraft plugin ---

    @commands.command(name="smplink")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def smplink(self, ctx: commands.Context):
        """DM a new code that connects the Minecraft server. It replaces any earlier code."""
        code = secrets.token_urlsafe(32)
        try:
            await ctx.author.send(
                "Open `plugins/IngloSMPDiscord/config.yml` in your Minecraft host's file manager and change the `secret` line to:\n"
                f"```\nsecret: \"{code}\"\n```"
                "Save the file and restart the Minecraft server.\n"
                "⚠️ **Don't put this code in a command, the console or chat.** Commands are posted publicly in the antiadminabuse channel.\n"
                "Keep it private. Anyone with this code can whitelist players and post announcements. "
                "Running `?smplink` again makes a new code and disables this one.")
        except discord.Forbidden:
            await ctx.reply("I can't DM you. Allow DMs from this server and try again.", mention_author=False)
            return
        self.smp_config(ctx.guild.id)["secret"] = code
        await self.bot.store.save()
        await ctx.reply("✅ I sent you the code in a DM.", mention_author=False)

    @commands.command(name="smpstatus")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def smpstatus(self, ctx: commands.Context):
        """Show whether the Minecraft server is connected."""
        config = self.smp_config(ctx.guild.id)
        entries = config.get("whitelist", {}).values()
        last = self.last_sync.get(ctx.guild.id)
        if not config.get("secret"):
            link = "not linked yet, use `?smplink`"
        elif last is None:
            link = "linked, but I haven't heard from the server since I started"
        else:
            link = f"last heard from the server <t:{int(last['time'])}:R>"
            if not last["whitelist_on"]:
                link += "\n⚠️ The whitelist is off on the Minecraft server, so anyone can join. Turn it on with `/whitelist on`."
        await ctx.reply(f"**Minecraft server:** {link}\n"
                        f"**Whitelisted through Discord:** {sum(e.get('state') == 'added' for e in entries)}\n"
                        f"**Waiting:** {sum(e.get('state') == 'pending' for e in entries)}", mention_author=False)

    @commands.command(name="online")
    @commands.guild_only()
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def online(self, ctx: commands.Context):
        """Show who is on the Minecraft server."""
        last = self.last_sync.get(ctx.guild.id)
        if last is None or time.time() - last["time"] > 30:
            await ctx.reply("The Minecraft server is offline right now.", mention_author=False)
            return
        names = last["players"]
        text = f"🟢 **{len(names)} online**"
        if names:
            text += "\n" + ", ".join(discord.utils.escape_markdown(n) for n in names[:60])
        await ctx.reply(text, mention_author=False, allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="stats")
    @commands.guild_only()
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def stats(self, ctx: commands.Context, *, who: str = ""):
        """Show SMP stats: yours, those of @someone, or of a Minecraft username."""
        config = self.smp_config(ctx.guild.id)
        accounts = config.get("whitelist", {})
        mention = re.fullmatch(r"<@!?(\d+)>", who.strip())
        if mention or not who.strip():
            entry = accounts.get(mention.group(1) if mention else str(ctx.author.id))
            if not entry or entry.get("state") != "added":
                where = f"<#{config['whitelist_channel_id']}>" if config.get("whitelist_channel_id") else "the whitelist channel"
                text = ("They haven't linked a Minecraft account yet." if mention else
                        f"I don't know your Minecraft account yet. Type your username in {where} to link it.")
                await ctx.reply(text, mention_author=False)
                return
            profile = entry
        else:
            if not USERNAME.fullmatch(who.strip()):
                await ctx.reply("Use `?stats`, `?stats @someone` or `?stats MinecraftName`.", mention_author=False)
                return
            try:
                profile = await self.lookup(who.strip())
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                await ctx.reply("I couldn't check that username right now. Try again in a minute.", mention_author=False)
                return
            if profile is None:
                await ctx.reply("There's no Minecraft Java account with that name.", mention_author=False)
                return
        last = self.last_sync.get(ctx.guild.id)
        if last is None or time.time() - last["time"] > 30:
            await ctx.reply("The Minecraft server is offline right now, so I can't get the stats.", mention_author=False)
            return
        if not last["stats"]:
            await ctx.reply("Stats will work once the Minecraft server has the newest plugin.", mention_author=False)
            return
        async with ctx.typing():
            values = await self.fetch_stats(ctx.guild.id, profile["uuid"].replace("-", ""))
        if values is None:
            await ctx.reply("The Minecraft server didn't answer. Try again in a moment.", mention_author=False)
            return
        name = discord.utils.escape_markdown(profile["name"])
        if not values:
            await ctx.reply(f"**{name}** hasn't played on the SMP yet.", mention_author=False)
            return
        embed = discord.Embed(title=f"📊 {name}", colour=discord.Colour(0x57D69A))
        embed.set_thumbnail(url=f"https://mc-heads.net/avatar/{profile['uuid']}/128")
        for row in values[:20]:
            embed.add_field(name=str(row["name"])[:60], value=str(row["value"])[:60] or "0", inline=True)
        await ctx.reply(embed=embed, mention_author=False, allowed_mentions=discord.AllowedMentions.none())

    def register_web_routes(self, app: web.Application):
        app.router.add_post("/smp/sync", self.web_sync)

    async def web_sync(self, request: web.Request) -> web.Response:
        """The plugin reports events and whitelist results here and picks up new whitelist work."""
        stamp = request.headers.get("X-SMP-Time", "")
        signature = request.headers.get("X-SMP-Signature", "")
        body = await request.text()
        if not re.fullmatch(r"[0-9]{1,12}", stamp) or not re.fullmatch(r"[0-9a-f]{64}", signature):
            return web.json_response({"error": "unauthorized"}, status=401)
        guild_id = secret = None
        for key, config in self.bot.store.data.get("smp_config", {}).items():
            candidate = config.get("secret")
            if candidate and hmac.compare_digest(sign(candidate, stamp, body), signature):
                guild_id, secret = int(key), candidate
                break
        if secret is None:
            return web.json_response({"error": "unauthorized"}, status=401)
        if abs(time.time() - int(stamp)) > MAX_CLOCK_SKEW:
            return web.json_response({"error": "clock"}, status=401)
        try:
            payload = json.loads(body)
            nonce, events, results = str(payload["nonce"]), list(payload["events"]), list(payload["results"])
            status = dict(payload["status"])
            # Missing in plugin 1.0.0, which has no chat link.
            chat = [c for c in payload["chat"] if isinstance(c, dict)][:50] if "chat" in payload else None
            board = payload.get("board") if isinstance(payload.get("board"), dict) else None
            calendar = payload.get("calendar") if isinstance(payload.get("calendar"), dict) else None
            stats = [s for s in payload.get("stats") or [] if isinstance(s, dict)][:50]
            players = [str(n)[:16] for n in status.get("players") or []][:200]
        except (ValueError, KeyError, TypeError):
            return web.json_response({"error": "bad request"}, status=400)
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return web.json_response({"error": "not ready"}, status=503)
        self.last_sync[guild_id] = {"time": time.time(), "whitelist_on": bool(status.get("whitelist")),
                                    "players": players, "chat": chat is not None,
                                    "stats": "stats" in payload}  # plugin 1.2.0 and newer
        for item in stats:
            values = [v for v in item.get("values") or [] if isinstance(v, dict) and "name" in v and "value" in v]
            future = self.stats_waiting.get((guild_id, str(item.get("uuid")).replace("-", "")))
            if future and not future.done():
                future.set_result(values)
        if board is not None:
            self.boards[guild_id] = board
            if guild_id not in self.board_busy:
                self.board_busy.add(guild_id)
                asyncio.create_task(self.update_leaderboard(guild))
        if calendar is not None and calendar != self.smp_config(guild_id).get("calendar"):
            self.smp_config(guild_id)["calendar"] = calendar
            await self.bot.store.save()
            asyncio.create_task(self.refresh_dates(guild))
        async with self.sync_lock:
            accepted = [e["key"] for e in events[:20]
                        if isinstance(e, dict) and isinstance(e.get("key"), str) and await self.announce(guild, e)]
            await self.apply_results(guild, results[:100])
            config = self.smp_config(guild_id)
            work = [{"id": e["task"], "action": "add", "name": e["name"], "uuid": e["uuid"]}
                    for e in config.get("whitelist", {}).values() if e.get("state") == "pending"]
            work += [{**e, "action": "remove"} for e in config.get("removals", [])]
        answer = {"nonce": nonce, "accepted": accepted, "whitelist": work[:50]}
        if (boosters := self.boosters(guild)) is not None:
            answer["boosters"] = boosters
        if chat is not None:
            self.receive_game_chat(guild_id, chat)
            waiting = self.to_game.pop(guild_id, ())
            answer["chat"] = [{"name": m["name"], "text": m["text"]} for m in waiting if time.time() - m["time"] < 60]
        if wanted := self.stats_wanted.pop(guild_id, None):
            answer["stats"] = sorted(wanted)
        reply = json.dumps(answer)
        return web.Response(text=reply, content_type="application/json", headers={"X-SMP-Signature": sign(secret, nonce, reply)})

    async def announce(self, guild: discord.Guild, event: dict) -> bool:
        """Post one event. True means the plugin can forget it, False means it should try again."""
        config = self.smp_config(guild.id)
        seen = config.setdefault("announced", [])
        if event["key"] in seen:
            return True
        content = announcement_text(event)
        if content is None:
            log.warning("Unknown SMP event type: %r", event.get("type"))
            return True
        channel = guild.get_channel(int(config.get("announcements_channel_id") or 0))
        if not isinstance(channel, discord.TextChannel):
            return False
        role = guild.get_role(int(config.get("event_role_id" if event.get("type") == "event_soon" else "ping_role_id") or 0))
        try:
            await channel.send(
                content=role.mention if role else None,
                embed=discord.Embed(title=content[0], description=content[1], colour=discord.Colour(0x57D69A)),
                view=PingRoleView(self),
                allowed_mentions=discord.AllowedMentions(everyone=False, users=False, roles=[role] if role else False))
        except discord.HTTPException:
            log.exception("Could not post an SMP announcement in guild %s", guild.id)
            return False
        seen.append(event["key"][:100])
        del seen[:-200]
        await self.bot.store.save()
        return True

    async def ensure_event_role(self, guild: discord.Guild):
        """Create the event ping role once, and put its button on the first announcement."""
        config = self.smp_config(guild.id)
        if "event_role_id" in config and (guild.get_role(int(config["event_role_id"])) or not self.setup_lock.locked()):
            return  # deleted on purpose; ?smpsetup brings it back
        try:
            role = discord.utils.get(guild.roles, name=EVENT_ROLE_NAME) or await guild.create_role(
                name=EVENT_ROLE_NAME, colour=discord.Colour(0xFF9A3C), reason="SMP event pings")
            config["event_role_id"] = role.id
            await self.bot.store.save()
            channel = guild.get_channel(int(config.get("announcements_channel_id") or 0))
            if config.get("announcements_intro_id") and isinstance(channel, discord.TextChannel):
                await channel.get_partial_message(int(config["announcements_intro_id"])).edit(view=PingRoleView(self))
        except discord.HTTPException:
            log.exception("Could not set up the SMP event ping role")

    def boosters(self, guild: discord.Guild) -> list[str] | None:
        """Minecraft accounts of linked members who boost the server, or None while the member list isn't loaded."""
        if not guild.chunked:
            return None
        boosting = {str(m.id) for m in guild.premium_subscribers}
        return sorted(e["uuid"] for user_id, e in self.smp_config(guild.id).get("whitelist", {}).items()
                      if user_id in boosting and e.get("state") == "added")

    # --- Status, stats and leaderboard ---

    async def fetch_stats(self, guild_id: int, uuid: str) -> list | None:
        """Ask the plugin for one player's numbers; it picks the question up with its next call."""
        key = (guild_id, uuid)
        future = self.stats_waiting.get(key)
        if future is None:
            future = self.stats_waiting[key] = asyncio.get_running_loop().create_future()
            self.stats_wanted.setdefault(guild_id, set()).add(uuid)
        try:
            return await asyncio.wait_for(asyncio.shield(future), 12)
        except asyncio.TimeoutError:
            return None
        finally:
            if self.stats_waiting.get(key) is future:
                del self.stats_waiting[key]

    def status_text(self) -> str:
        """What the bot shows under its name."""
        now = time.time()
        counts = [len(s["players"]) for s in self.last_sync.values() if now - s["time"] < 60]
        if not counts:
            return self.bot.default_status
        return f"{sum(counts)} player{'' if sum(counts) == 1 else 's'} on the SMP"

    async def keep_status(self):
        await self.bot.wait_until_ready()
        while True:
            text = self.status_text()
            if text != self.shown_status:
                try:
                    await self.bot.change_presence(activity=discord.Activity(type=discord.ActivityType.watching, name=text))
                    self.shown_status = text
                except Exception:
                    log.exception("Could not update the status")
            await asyncio.sleep(20)

    @commands.Cog.listener()
    async def on_ready(self):
        self.shown_status = None  # a new session starts with the default status
        for guild in self.bot.guilds:
            if self.smp_config(guild.id).get("category_id"):
                await self.ensure_event_role(guild)
                await self.update_calendar(guild)
                await self.update_info(guild)

    async def update_info(self, guild: discord.Guild):
        """Post the guide in smp-info, and edit it when its text changed."""
        try:
            async with self.info_lock:
                config = self.smp_config(guild.id)
                if "info_channel_id" not in config:
                    await self.create_channel(guild, config, "info")
                channel = guild.get_channel(int(config.get("info_channel_id") or 0))
                if not isinstance(channel, discord.TextChannel):
                    return  # deleted on purpose; ?smpsetup brings it back
                messages = info_messages(config)
                version = hashlib.sha256(json.dumps([[e.to_dict() for e in m] for m in messages]).encode()).hexdigest()
                if config.get("info_version") == version and config.get("info_posted_in") == channel.id:
                    return
                hook = await self.chat_webhook(channel)
                old = config.get("info_message_ids", []) if config.get("info_posted_in") == channel.id else []
                if len(old) == len(messages):
                    try:
                        for message_id, embeds in zip(old, messages):
                            await hook.edit_message(int(message_id), embeds=embeds)
                        config["info_version"] = version
                        await self.bot.store.save()
                        return
                    except discord.NotFound:
                        pass  # one was deleted: post them all again, in order
                for message_id in old:
                    try:
                        await hook.delete_message(int(message_id))
                    except discord.NotFound:
                        pass
                look = {"username": f"{guild.name} SMP"[:80], "avatar_url": guild.me.display_avatar.url}
                look["username"] = re.sub(r"(?i)discord|clyde", lambda m: m.group()[0] + "." + m.group()[1:], look["username"])
                config.update(info_message_ids=[], info_posted_in=channel.id, info_version=None)
                for embeds in messages:
                    sent = await hook.send(embeds=embeds, wait=True, **look)
                    config["info_message_ids"].append(sent.id)
                config["info_version"] = version
                await self.bot.store.save()
        except Exception:
            log.exception("Could not update smp-info")

    async def refresh_dates(self, guild: discord.Guild):
        await self.update_calendar(guild)
        await self.update_info(guild)

    async def update_calendar(self, guild: discord.Guild):
        """Keep the one message in smp-calendar up to date."""
        try:
            async with self.calendar_lock:
                config = self.smp_config(guild.id)
                if "calendar_channel_id" not in config:
                    await self.create_channel(guild, config, "calendar")
                channel = guild.get_channel(int(config.get("calendar_channel_id") or 0))
                if not isinstance(channel, discord.TextChannel):
                    return  # deleted on purpose; ?smpsetup brings it back
                embed = calendar_embed(config)
                version = hashlib.sha256(f"{channel.id}{json.dumps(embed.to_dict())}".encode()).hexdigest()
                if config.get("calendar_version") == version:
                    return
                try:
                    if not config.get("calendar_message_id"):
                        raise LookupError
                    await channel.get_partial_message(int(config["calendar_message_id"])).edit(embed=embed)
                except (LookupError, discord.NotFound):
                    config["calendar_message_id"] = (await channel.send(embed=embed)).id
                config["calendar_version"] = version
                await self.bot.store.save()
        except Exception:
            log.exception("Could not update smp-calendar")

    async def update_leaderboard(self, guild: discord.Guild):
        try:
            config = self.smp_config(guild.id)
            if "leaderboard_channel_id" not in config:
                await self.create_channel(guild, config, "leaderboard")
            channel = guild.get_channel(int(config.get("leaderboard_channel_id") or 0))
            if not isinstance(channel, discord.TextChannel):
                return  # deleted on purpose; ?smpsetup brings it back
            embed = leaderboard_embed(self.boards[guild.id])
            if config.get("leaderboard_message_id"):
                try:
                    await channel.get_partial_message(int(config["leaderboard_message_id"])).edit(embed=embed)
                    return
                except discord.NotFound:
                    pass
            message = await channel.send(embed=embed)
            config["leaderboard_message_id"] = message.id
            await self.bot.store.save()
        except Exception:
            log.exception("Could not update the SMP leaderboard")
        finally:
            self.board_busy.discard(guild.id)

    async def create_channel(self, guild: discord.Guild, config: dict, key: str):
        category = guild.get_channel(int(config.get("category_id") or 0))
        if not isinstance(category, discord.CategoryChannel):
            return
        name = next(n for k, n, _ in SMP_TEXT_CHANNELS if k == key)
        channel = next((c for c in category.text_channels if channel_key(c.name) == channel_key(name)), None)
        if channel is None:
            channel = await guild.create_text_channel(
                name, category=category, overwrites=self.read_only_overwrites(guild, category), reason=f"SMP {key}")
            above = guild.get_channel(int(config.get({"info": "announcements_channel_id", "calendar": "info_channel_id"}.get(key, "")) or 0))
            if above:
                try:
                    await channel.move(after=above, reason=f"SMP {key}")
                except (discord.HTTPException, ValueError):
                    log.warning("Could not move smp-%s up", key)
        config[f"{key}_channel_id"] = channel.id
        await self.bot.store.save()

    @staticmethod
    def read_only_overwrites(guild: discord.Guild, category: discord.CategoryChannel) -> dict:
        overwrites = dict(category.overwrites)
        everyone = overwrites.get(guild.default_role, discord.PermissionOverwrite())
        everyone.update(send_messages=False, create_public_threads=False,
                        create_private_threads=False, send_messages_in_threads=False)
        overwrites[guild.default_role] = everyone
        mine = overwrites.get(guild.me, discord.PermissionOverwrite())
        mine.update(view_channel=True, send_messages=True, embed_links=True, read_message_history=True)
        overwrites[guild.me] = mine
        return overwrites

    # --- Chat link ---

    def receive_game_chat(self, guild_id: int, items: list[dict]):
        """Queue lines from the game. The plugin repeats a line until a call succeeds, so skip known ones."""
        seen = self.seen_chat.setdefault(guild_id, deque(maxlen=500))
        for item in items:
            key = str(item.get("id"))[:64]
            if key in seen:
                continue
            seen.append(key)
            line = chat_line(item, self.smp_config(guild_id))
            if line and not self.from_game.full():
                self.from_game.put_nowait((guild_id, *line))

    async def post_game_chat(self):
        """Post game lines one by one; quick lines by the same player are joined to stay under Discord's limits."""
        while True:
            batch = [await self.from_game.get()]
            await asyncio.sleep(0.3)
            while not self.from_game.empty():
                batch.append(self.from_game.get_nowait())
            groups: list[list] = []
            for guild_id, name, uuid, text in batch:
                last = groups[-1] if groups else None
                if last and last[0] == guild_id and last[2] == uuid and (uuid or not last[2]) and len(last[3]) + len(text) < 1800:
                    last[3] += "\n" + text
                else:
                    groups.append([guild_id, name, uuid, text])
            for group in groups:
                try:
                    await self.post_line(*group)
                except Exception:
                    log.exception("Could not post game chat")

    async def post_line(self, guild_id: int, name: str, uuid: str | None, text: str):
        guild = self.bot.get_guild(guild_id)
        channel = guild.get_channel(int(self.smp_config(guild_id).get("chat_channel_id") or 0)) if guild else None
        if not isinstance(channel, discord.TextChannel):
            return
        quiet = {"allowed_mentions": discord.AllowedMentions.none(), "suppress_embeds": True}
        if uuid and channel.permissions_for(guild.me).manage_webhooks:
            # Discord refuses these words in a webhook name.
            shown = re.sub(r"(?i)discord|clyde", lambda m: m.group()[0] + "." + m.group()[1:], name)
            for attempt in range(2):
                try:
                    hook = await self.chat_webhook(channel)
                    await hook.send(text, username=shown, avatar_url=f"https://mc-heads.net/avatar/{uuid}/128", **quiet)
                    return
                except discord.NotFound:  # somebody deleted the webhook
                    self.webhooks.pop(channel.id, None)
                except discord.HTTPException:
                    log.exception("Could not use the SMP chat webhook")
                    break
        if uuid:
            text = "\n".join(f"**{discord.utils.escape_markdown(name)}**: {line}" for line in text.split("\n"))
        await channel.send(text, **quiet)

    async def chat_webhook(self, channel: discord.TextChannel) -> discord.Webhook:
        hook = self.webhooks.get(channel.id)
        if hook is None:
            mine = [h for h in await channel.webhooks() if h.user == self.bot.user and h.token]
            hook = mine[0] if mine else await channel.create_webhook(name="SMP", reason="Minecraft SMP")
            self.webhooks[channel.id] = hook
        return hook

    def send_to_game(self, message: discord.Message, config: dict):
        last = self.last_sync.get(message.guild.id)
        if not last or not last["chat"] or time.time() - last["time"] > 30:
            return
        text = " ".join(message.clean_content.split())
        if text.startswith(("?", "!", "/")):
            return
        text = hide_address(text, config)
        if len(text) > CHAT_LIMIT:
            text = text[:CHAT_LIMIT - 1] + "…"
        if message.attachments:
            text = f"{text} [file]".strip()
        elif message.stickers and not text:
            text = "[sticker]"
        if text:
            name = " ".join(hide_address(message.author.display_name, config).split())[:32]
            self.to_game.setdefault(message.guild.id, deque(maxlen=30)).append(
                {"id": message.id, "name": name, "text": text, "time": time.time()})

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent):
        """Something automod removes right away should not reach the game."""
        waiting = self.to_game.get(payload.guild_id)
        if waiting:
            self.to_game[payload.guild_id] = deque((m for m in waiting if m["id"] != payload.message_id), maxlen=30)

    # --- Whitelist channel ---

    async def mark(self, guild: discord.Guild, entry: dict, emoji: str):
        channel = guild.get_channel(int(entry.get("channel_id") or 0))
        if channel is None or guild.me is None:
            return
        message = channel.get_partial_message(int(entry["message_id"]))
        try:
            await message.remove_reaction(WAITING, guild.me)
        except discord.HTTPException:
            pass
        try:
            await message.add_reaction(emoji)
        except discord.HTTPException:
            pass

    async def apply_results(self, guild: discord.Guild, results: list):
        config = self.smp_config(guild.id)
        done = {r["id"]: bool(r.get("ok")) for r in results if isinstance(r, dict) and isinstance(r.get("id"), str)}
        if not done:
            return
        changed = False
        for entry in config.get("whitelist", {}).values():
            if entry.get("state") == "pending" and entry["task"] in done:
                entry["state"] = "added" if done[entry["task"]] else "failed"
                changed = True
                await self.mark(guild, entry, ADDED if entry["state"] == "added" else FAILED)
        removals = config.get("removals", [])
        left = [e for e in removals if e["id"] not in done]
        if len(left) != len(removals):
            config["removals"] = left
            changed = True
        if changed:
            await self.bot.store.save()

    async def hint(self, message: discord.Message, text: str):
        try:
            await message.reply(text, delete_after=12)
            await message.delete(delay=12)
        except discord.HTTPException:
            pass

    async def lookup(self, username: str) -> dict | None:
        """The real name and UUID of a Minecraft Java account, or None if it doesn't exist."""
        async with self.bot.session.get(
                f"https://api.mojang.com/users/profiles/minecraft/{username}",
                timeout=aiohttp.ClientTimeout(total=10)) as response:
            if response.status in (204, 404):
                return None
            response.raise_for_status()
            data = await response.json(content_type=None)
        if not re.fullmatch(r"[0-9a-f]{32}", str(data.get("id"))) or not USERNAME.fullmatch(str(data.get("name"))):
            raise ValueError("Unexpected Mojang response")
        return {"name": data["name"], "uuid": data["id"]}

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.guild is None or message.author.bot:
            return
        config = self.bot.store.data.get("smp_config", {}).get(str(message.guild.id))
        if not config:
            return
        if message.channel.id == config.get("chat_channel_id"):
            self.send_to_game(message, config)
            return
        if message.channel.id != config.get("whitelist_channel_id"):
            return
        text = message.content.strip()
        if text.startswith(("?", "!")):
            return
        if not USERNAME.fullmatch(text):
            await self.hint(message, "Send only your Minecraft username here: 3 to 16 letters, numbers or underscores.")
            return
        try:
            profile = await self.lookup(text)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            await self.hint(message, "I couldn't check that username right now. Try again in a minute.")
            return
        if profile is None:
            await self.hint(message, "There's no Minecraft Java account with that name. Check the spelling.")
            return
        async with self.sync_lock:
            entries = config.setdefault("whitelist", {})
            user_id = str(message.author.id)
            if any(e["uuid"] == profile["uuid"] and e.get("state") != "failed" for key, e in entries.items() if key != user_id):
                taken = True
            else:
                taken = False
                old = entries.get(user_id)
                if old and old["uuid"] != profile["uuid"] and old.get("state") != "failed":
                    config.setdefault("removals", []).append(
                        {"id": secrets.token_hex(8), "name": old["name"], "uuid": old["uuid"]})
                # Someone taking back an earlier name must not have it removed again afterwards.
                config["removals"] = [e for e in config.get("removals", []) if e["uuid"] != profile["uuid"]]
                entries[user_id] = {**profile, "state": "pending", "task": secrets.token_hex(8),
                                    "channel_id": message.channel.id, "message_id": message.id}
                await self.bot.store.save()
        if taken:
            await self.hint(message, "Someone else already used that username. Ask staff if it's yours.")
            return
        try:
            await message.add_reaction(WAITING)
        except discord.HTTPException:
            pass

    @commands.command(name="removetiers")
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    @commands.bot_has_guild_permissions(manage_channels=True, manage_roles=True)
    async def removetiers(self, ctx: commands.Context):
        """Preview, then delete the old tier channels, categories and roles."""
        trivia = self.bot.get_cog("TriviaCog")
        if trivia is None or trivia.db is None:
            await ctx.reply("I can't reach MongoDB, so I don't know which channels the tier system used. "
                            "Check `MONGO_URI` and try again.", mention_author=False)
            return
        config = await trivia.setting(ctx.guild.id)
        channels, categories, roles, kept = find_tier_items(ctx.guild, config)
        if not (channels or categories or roles):
            await ctx.reply("There are no tier channels or roles left.", mention_author=False)
            return
        if ctx.channel.id in {c.id for c in channels}:
            await ctx.reply("This channel is one of the ones being deleted. Run the command somewhere else.", mention_author=False)
            return
        lines = [f"**Channels to delete ({len(channels)})**"]
        lines += [f"• {c.mention} `{c.name}`" + (f" in {c.category.name}" if c.category else "") for c in channels]
        lines += ["", f"**Categories to delete once empty ({len(categories)})**"] + [f"• {c.name}" for c in categories]
        lines += ["", f"**Roles to delete ({len(roles)})**"] + [f"• {r.name} ({len(r.members)} members)" for r in roles]
        if kept:
            lines += ["", f"**Kept, not tier channels ({len(kept)})**"] + [f"• {c.mention}" for c in kept]
        for page in chunk_lines(lines):
            await ctx.send(page, allowed_mentions=discord.AllowedMentions.none())
        view = RemoveTiersView(self, ctx.author.id, [c.id for c in channels], [c.id for c in categories], [r.id for r in roles])
        await ctx.send("⚠️ This permanently deletes those channels with all their messages. It can't be undone.", view=view)

    async def delete_tier_items(self, guild, channel_ids, category_ids, role_ids, actor) -> list[str]:
        reason = f"Tier system removed by {actor}"
        deleted_channels = deleted_roles = 0
        notes = []
        for channel_id in channel_ids:
            channel = guild.get_channel(channel_id)
            if channel is None:
                continue
            try:
                await channel.delete(reason=reason)
                deleted_channels += 1
            except discord.NotFound:
                continue
            except discord.HTTPException as exc:
                notes.append(f"⚠️ Couldn't delete #{channel.name}: {exc.text or exc.status}")
        for category_id in category_ids:
            category = guild.get_channel(category_id)
            if category is None:
                continue
            remaining = [c for c in guild.channels
                         if getattr(c, "category_id", None) == category_id and c.id not in channel_ids]
            blocked = any(guild.get_channel(i) and guild.get_channel(i).category_id == category_id
                          for i in channel_ids) and any(n.startswith("⚠️") for n in notes)
            try:
                if not remaining and not blocked:
                    await category.delete(reason=reason)
                elif remaining and plain_name(category.name) in TIER_CATEGORIES:
                    await category.edit(name=KEPT_CATEGORY_NAME, reason=reason)
                    notes.append(f"Renamed the old tier category to **{KEPT_CATEGORY_NAME}** because other channels are still in it.")
                else:
                    notes.append(f"Left **{category.name}** because it still has channels in it.")
            except discord.NotFound:
                continue
            except discord.HTTPException as exc:
                notes.append(f"⚠️ Couldn't change the category {category.name}: {exc.text or exc.status}")
        for role_id in role_ids:
            role = guild.get_role(role_id)
            if role is None:
                continue
            try:
                await role.delete(reason=reason)
                deleted_roles += 1
            except discord.NotFound:
                continue
            except discord.HTTPException:
                notes.append(f"⚠️ Couldn't delete the role {role.name}. Move my highest role above it and run `?removetiers` again.")
        return [f"Done. Deleted **{deleted_channels}** channels and **{deleted_roles}** roles.", *notes]

    async def cog_command_error(self, ctx: commands.Context, error: commands.CommandError):
        error = getattr(error, "original", error)
        if isinstance(error, commands.MissingPermissions):
            text = "You don't have permission to use this command."
        elif isinstance(error, commands.BotMissingPermissions):
            text = "I'm missing permissions: " + ", ".join(error.missing_permissions).replace("_", " ")
        elif isinstance(error, commands.MissingRequiredArgument):
            text = "Usage: `?smpip <ip>`"
        elif isinstance(error, discord.Forbidden):
            text = "Discord blocked that. Check that I have Manage Channels and can see the channels involved."
        else:
            log.error("SMP command failed", exc_info=error)
            text = "Something went wrong. Check the bot logs."
        await ctx.reply(text, mention_author=False)


async def setup(bot):
    await bot.add_cog(SMPCog(bot))
