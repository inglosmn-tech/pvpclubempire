"""Community utilities: meow roles, birthdays, suggestions, welcome, autoroles and logs."""
from __future__ import annotations

import asyncio
import logging
import random
import time
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands, tasks

log = logging.getLogger("pvpclub-empire.community")

MEOW_ROLE_SPECS = {
    "meow": ("Meow", 0xFF9CEE),
    "rookie": ("Meow Rookie", 0xA0A0A0),
    "enthusiast": ("Meow Enthusiast", 0xE67E22),
    "master": ("Meow Master", 0x42C7D7),
    "legend": ("Meow Legend", 0xE5B83B),
    "king": ("meowking", 0x8E44AD),
}
MEOW_THRESHOLDS = [(250, "legend"), (100, "master"), (50, "enthusiast"), (10, "rookie")]


def make_embed(title: str, description: str = "", color: int = 0x5865F2) -> discord.Embed:
    e = discord.Embed(title=title, description=description, color=color)
    e.set_footer(text="PVPClub Empire • Community")
    return e


class SuggestionReviewView(discord.ui.View):
    def __init__(self, *, disabled: bool = False):
        super().__init__(timeout=None)
        if disabled:
            for child in self.children:
                child.disabled = True

    async def _decide(self, interaction: discord.Interaction, status: str, color: int):
        if not isinstance(interaction.user, discord.Member) or not (
            interaction.user.guild_permissions.manage_messages
            or interaction.user.guild_permissions.manage_guild
        ):
            await interaction.response.send_message("Only moderators can review suggestions.", ephemeral=True)
            return
        if not interaction.message or not interaction.message.embeds:
            await interaction.response.send_message("This suggestion message is unavailable.", ephemeral=True)
            return
        old = interaction.message.embeds[0]
        new = discord.Embed.from_dict(old.to_dict())
        new.color = color
        new.add_field(name="Review status", value=f"**{status}** • reviewed by {interaction.user.mention}", inline=False)
        new.timestamp = discord.utils.utcnow()
        # Replace only this message's view; never mutate the shared persistent view.
        await interaction.response.edit_message(embed=new, view=SuggestionReviewView(disabled=True))

    @discord.ui.button(label="Approve", style=discord.ButtonStyle.success, custom_id="suggestion:approve")
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._decide(interaction, "Approved", 0x57D69A)

    @discord.ui.button(label="Reject", style=discord.ButtonStyle.danger, custom_id="suggestion:reject")
    async def reject(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._decide(interaction, "Rejected", 0xFF647C)


class RoleDeleteConfirmView(discord.ui.View):
    def __init__(self, *, requester_id: int, role: discord.Role):
        super().__init__(timeout=30)
        self.requester_id = requester_id
        self.role = role
        self.result: bool | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message("Only the moderator who started this confirmation can use these buttons.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Confirm delete", style=discord.ButtonStyle.danger, emoji="🗑️")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.result = True
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(content=f"Deleting role {self.role.name}…", view=self)
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.result = False
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(content="Role deletion cancelled.", view=self)
        self.stop()


class CommunityCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.meow_response_last: dict[int, float] = {}

    @commands.group(name="staffguide", invoke_without_command=True)
    @commands.guild_only()
    async def staffguide(self, ctx: commands.Context):
        await ctx.reply("Use `?staffguide setup` to create or refresh the private staff guide.", mention_author=False)

    @staffguide.command(name="setup")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @commands.bot_has_guild_permissions(manage_roles=True, manage_channels=True, send_messages=True, embed_links=True)
    async def staffguide_setup(self, ctx: commands.Context):
        """Create the Senior Helper role and a private, readable staff guide."""
        guild = ctx.guild
        if guild is None or guild.me is None:
            return

        # Helpers can handle everyday chat moderation, but cannot manage staff,
        # channels, bans, or server-wide settings.
        senior_helper_permissions = discord.Permissions(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            embed_links=True,
            attach_files=True,
            manage_messages=True,
            moderate_members=True,
            manage_nicknames=True,
            add_reactions=True,
            use_external_emojis=True,
        )
        role = discord.utils.get(guild.roles, name="Senior Helper")
        try:
            if role is None:
                role = await guild.create_role(
                    name="Senior Helper",
                    colour=discord.Colour(0x5865F2),
                    hoist=False,
                    mentionable=False,
                    permissions=senior_helper_permissions,
                    reason=f"Staff guide setup by {ctx.author} ({ctx.author.id})",
                )
            else:
                if role >= guild.me.top_role:
                    await ctx.reply(
                        "I found the Senior Helper role, but it's above my highest role. Move my bot role above it and run this again.",
                        mention_author=False,
                    )
                    return
                await role.edit(
                    colour=discord.Colour(0x5865F2),
                    permissions=senior_helper_permissions,
                    reason=f"Refresh Senior Helper permissions via staff guide setup by {ctx.author}",
                )
        except discord.Forbidden:
            await ctx.reply("I can't create or update Senior Helper. Give me Manage Roles and move my bot role above it.", mention_author=False)
            return
        except discord.HTTPException:
            log.exception("Could not create/update Senior Helper in guild %s", guild.id)
            await ctx.reply("Discord couldn't create the Senior Helper role. Try again in a moment.", mention_author=False)
            return

        # Grant access only to established staff roles and Senior Helper.
        staff_roles = [
            candidate for candidate in guild.roles
            if candidate != role and (
                candidate.permissions.administrator
                or candidate.permissions.manage_guild
                or candidate.permissions.manage_channels
                or candidate.permissions.manage_messages
                or candidate.permissions.moderate_members
                or candidate.permissions.kick_members
                or candidate.permissions.ban_members
            )
        ]
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            role: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True,
                embed_links=True, add_reactions=True,
            ),
        }
        for staff_role in staff_roles:
            overwrites[staff_role] = discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True,
                embed_links=True, add_reactions=True,
            )

        channel = discord.utils.get(guild.text_channels, name="staff-guide")
        try:
            if channel is None:
                channel = await guild.create_text_channel(
                    "staff-guide",
                    overwrites=overwrites,
                    topic="Private staff quick guide • PVPClub Empire",
                    reason=f"Staff guide setup by {ctx.author} ({ctx.author.id})",
                )
            else:
                await channel.edit(
                    overwrites=overwrites,
                    topic="Private staff quick guide • PVPClub Empire",
                    reason=f"Refresh staff guide access by {ctx.author}",
                )
        except discord.Forbidden:
            await ctx.reply("The Senior Helper role is ready, but I couldn't create/update #staff-guide. Check Manage Channels.", mention_author=False)
            return
        except discord.HTTPException:
            log.exception("Could not create staff guide channel in guild %s", guild.id)
            await ctx.reply("Discord couldn't create or update #staff-guide. Try again in a moment.", mention_author=False)
            return

        guide = discord.Embed(
            title="🛡️ PVPClub Empire • Staff quick guide",
            description=(
                "Keep the server fun, welcoming and fair. You're here to help people — "
                "not to act like a boss. Be chill, be consistent, and ask another staff member if unsure."
            ),
            colour=discord.Colour(0x5865F2),
        )
        guide.add_field(
            name="👋 Everyday questions",
            value="Be friendly and point people to the right channel or info. If you don't know, say so and ask in staff chat. Don't guess.",
            inline=False,
        )
        guide.add_field(
            name="💬 Arguments & drama",
            value="Try a calm reminder first. Move heated arguments out of public chat if needed. Don't take sides or argue back.",
            inline=False,
        )
        guide.add_field(
            name="🚫 Spam, trolling & rule breaks",
            value="Delete obvious spam, explain what needs to stop, and use a timeout only if it continues or is disruptive. Match the response to what happened.",
            inline=False,
        )
        guide.add_field(
            name="⚠️ Harassment, slurs & threats",
            value="Save the relevant message/context, stop the behaviour, and alert senior staff/admins. For credible threats or immediate safety concerns, escalate straight away — don't handle it alone.",
            inline=False,
        )
        guide.add_field(
            name="🎫 Tickets & private reports",
            value="Listen, stay respectful, keep reports private, and only share details with staff who need to know. Don't promise outcomes before staff have reviewed it.",
            inline=False,
        )
        guide.add_field(
            name="🔨 Warnings & punishments",
            value="Explain the reason briefly and stay consistent. Never punish someone because you're annoyed. Don't ban, kick, change roles or change server settings unless your role explicitly allows it and staff policy says to.",
            inline=False,
        )
        guide.add_field(
            name="🤝 When in doubt",
            value="Pause and ask a Senior Helper or admin. A quick staff check is better than a rushed decision. Treat everyone fairly, including friends.",
            inline=False,
        )
        guide.set_footer(text="PVPClub Empire • Staff only")
        try:
            guide_message = None
            async for message in channel.history(limit=30):
                if message.author.id == self.bot.user.id and message.embeds:
                    if message.embeds[0].title == "🛡️ PVPClub Empire • Staff quick guide":
                        guide_message = message
                        break
            if guide_message:
                await guide_message.edit(embed=guide, view=None, allowed_mentions=discord.AllowedMentions.none())
            else:
                await channel.send(embed=guide, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.exception("Could not post staff guide in guild %s", guild.id)
            await ctx.reply(f"{role.mention} is ready and {channel.mention} exists, but I couldn't post the guide. Check Send Messages and Embed Links.", mention_author=False)
            return

        await ctx.reply(
            f"✅ Staff setup refreshed. Created/updated {role.mention} and posted the guide in {channel.mention}. "
            "Senior Helper can manage messages, timeout members and manage nicknames — but can't ban, kick, manage roles/channels or administer the server.",
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @staffguide_setup.error
    async def staffguide_setup_error(self, ctx: commands.Context, error: commands.CommandError):
        if isinstance(error, commands.MissingPermissions):
            await ctx.reply("You need Manage Server to set up the staff guide.", mention_author=False)
        elif isinstance(error, commands.BotMissingPermissions):
            await ctx.reply("I need Manage Roles, Manage Channels, Send Messages and Embed Links for this setup.", mention_author=False)
        else:
            log.exception("?staffguide setup failed", exc_info=error)
            await ctx.reply("I couldn't finish the staff guide setup. Check the bot logs for details.", mention_author=False)

    @commands.command(name="v5")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @commands.bot_has_guild_permissions(view_channel=True, send_messages=True, embed_links=True, read_message_history=True)
    async def v5(self, ctx: commands.Context):
        """Create or update the practical staff moderation guide in this channel."""
        guide = discord.Embed(
            title="🛡️ PVPClub Empire • Staff moderation guide",
            description="A quick reference for handling problems fairly. Start calm, use the lowest action that works, and ask senior staff if unsure. These are guidelines, not an automatic punishment ladder.",
            colour=discord.Colour(0x5865F2),
        )
        guide.add_field(name="1. 💬 Small issues", value=(
            "**Examples:** off-topic chat, mild arguing, annoying behaviour.\n"
            "**Do:** give a friendly reminder first. If it keeps happening, issue a **warning** with a clear reason.\n"
            "**Use:** /warn and check history with /warnings."
        ), inline=False)
        guide.add_field(name="2. ⚠️ Warnings & repeat behaviour", value=(
            "Keep warnings for clear rule breaks, not tiny honest mistakes. Explain what needs to change.\n"
            "Rough guide: first issue = reminder/warn; repeated issue = short timeout; continued behaviour = longer timeout. "
            "Always check /warnings first and consider how recent and serious they are."
        ), inline=False)
        guide.add_field(name="3. ⏱️ Timeout lengths", value=(
            "• Cooling down / repeated chat disruption: **5–10 minutes**\n"
            "• Keeps going after a warning: **30–60 minutes**\n"
            "• Repeated disruption or targeted insults: **6–24 hours**\n"
            "• Serious or repeated harassment: **1–7 days**, with senior staff approval\n\n"
            "Use /timeout (duration is entered in minutes). Use /untimeout if a timeout was a mistake or the situation is resolved. "
            "Do not jump to a long timeout for a first minor offence."
        ), inline=False)
        guide.add_field(name="4. 🚫 Slurs, hate & harassment", value=(
            "Do not brush this off as just a joke. Remove the message if needed, save the context, and alert senior staff. "
            "A deliberate slur or targeted harassment can justify an immediate timeout; repeated or severe cases should be escalated "
            "for a longer timeout or ban. Threats, stalking or doxxing go straight to admins."
        ), inline=False)
        guide.add_field(name="5. 🔨 Kick or ban?", value=(
            "**Kick:** a serious disruption where removing the person is needed, but a return is reasonable.\n"
            "**Ban:** severe behaviour, credible threats, ban evasion, or repeated serious offences after previous action. "
            "The bot ban command is permanent; there is no timed-ban option. Get senior/admin approval unless there is an urgent safety risk."
        ), inline=False)
        guide.add_field(name="6. 🧹 Spam, raids & suspicious links", value=(
            "Delete spam/flooding with /purge where appropriate. Timeout the account if it continues. "
            "For raids, scam links or many accounts at once, alert admins immediately and do not open suspicious links."
        ), inline=False)
        guide.add_field(name="7. 🎫 Tickets & reports", value=(
            "Listen first, keep the report private, ask for message links/screenshots if useful, and do not promise a punishment. "
            "Never share private reports outside the staff team. If a staff member is involved, pass it to a different senior/admin."
        ), inline=False)
        guide.add_field(name="8. 📝 Before you punish", value=(
            "1) Check context and previous warnings.  2) Save evidence/message links.  "
            "3) Pick a proportionate action.  4) Give a short, neutral reason.  5) Log/escalate serious cases.\n"
            "Never punish because you are annoyed or because someone is your friend/enemy. If unsure, pause and ask."
        ), inline=False)
        guide.set_footer(text="PVPClub Empire • Be fair, stay chill, keep the community safe")

        # Edit the existing guide in the channel where ?v5 is run.
        try:
            existing = None
            async for message in ctx.channel.history(limit=100):
                if message.author.id != self.bot.user.id or not message.embeds:
                    continue
                title = message.embeds[0].title or ""
                if title in {"🛡️ PVPClub Empire • Staff quick guide", "🛡️ PVPClub Empire • Staff moderation guide"}:
                    existing = message
                    break
            if existing:
                await existing.edit(embed=guide, view=None, allowed_mentions=discord.AllowedMentions.none())
                await ctx.message.add_reaction("✅")
            else:
                await ctx.send(embed=guide, allowed_mentions=discord.AllowedMentions.none())
                await ctx.message.add_reaction("✅")
        except discord.Forbidden:
            await ctx.reply("I need View Channel, Read Message History, Send Messages and Embed Links to update the guide here.", mention_author=False)
        except discord.HTTPException:
            log.exception("?v5 staff guide update failed in guild %s", ctx.guild.id)
            await ctx.reply("I could not update the staff guide. Check the bot logs and channel permissions.", mention_author=False)

    @v5.error
    async def v5_error(self, ctx: commands.Context, error: commands.CommandError):
        if isinstance(error, commands.MissingPermissions):
            await ctx.reply("You need Manage Server to update the staff moderation guide.", mention_author=False)
        elif isinstance(error, commands.BotMissingPermissions):
            await ctx.reply("I need View Channel, Read Message History, Send Messages and Embed Links here.", mention_author=False)
        else:
            log.exception("?v5 failed", exc_info=error)
            await ctx.reply("I could not update the staff guide. Check the Render logs for details.", mention_author=False)
    async def cog_load(self):
        # Re-register persistent suggestion review buttons after bot restarts.
        self.bot.add_view(SuggestionReviewView())
        self.birthday_watcher.start()
        self.storage_watcher.start()

    def cog_unload(self):
        self.birthday_watcher.cancel()
        self.storage_watcher.cancel()

    async def process_meow_message(self, message: discord.Message):
        """Count substring hits, but award the base role/streak only on exact 'meow'."""
        if not message.guild or message.author.bot:
            return
        content = (message.content or "").strip()
        contains_meow = "meow" in content.casefold()
        exact_meow = content.casefold() == "meow"
        if not contains_meow:
            return

        try:
            total = await self.bot.store.increment_meows(message.author.id, 1)
        except Exception:
            log.exception("Could not persist meow count for %s", message.author.id)
            return

        if exact_meow:
            try:
                await self.bot.store.record_meow_day(message.guild.id, message.author.id)
            except Exception:
                log.exception("Could not persist meow streak for %s", message.author.id)

            role_config = self.bot.store.data.get("meow_role_config", {}).get(str(message.guild.id), {})
            role_ids = role_config.get("roles", {}) if isinstance(role_config, dict) else {}
            meow_role_id = role_ids.get("meow")
            role = message.guild.get_role(int(meow_role_id)) if meow_role_id else discord.utils.get(message.guild.roles, name="Meow")
            if role and role not in message.author.roles:
                if message.guild.me and role < message.guild.me.top_role:
                    try:
                        await message.author.add_roles(role, reason="Member sent exactly 'meow'")
                    except discord.HTTPException:
                        log.warning("Could not assign the Meow role in guild %s", message.guild.id)

        await self._sync_meow_milestone_roles(message.author, total)
        await self._sync_meowking(message.guild, candidate_id=message.author.id, candidate_total=total)

        if exact_meow:
            now = time.monotonic()
            last = self.meow_response_last.get(message.channel.id, 0.0)
            if now - last >= 3.0:
                self.meow_response_last[message.channel.id] = now
                try:
                    await message.reply("meow", mention_author=False, allowed_mentions=discord.AllowedMentions.none())
                except discord.HTTPException:
                    pass

    async def _sync_meow_milestone_roles(self, member: discord.Member, total: int):
        config = self.bot.store.data.get("meow_role_config", {}).get(str(member.guild.id), {})
        role_ids = config.get("roles", {}) if isinstance(config, dict) else {}
        if not role_ids:
            return
        bot_member = member.guild.me
        if not bot_member or not bot_member.guild_permissions.manage_roles:
            return
        desired_key = next((key for threshold, key in MEOW_THRESHOLDS if total >= threshold), None)
        managed_keys = {"rookie", "enthusiast", "master", "legend"}
        desired_role = member.guild.get_role(int(role_ids[desired_key])) if desired_key and role_ids.get(desired_key) else None
        for key in managed_keys:
            role_id = role_ids.get(key)
            role = member.guild.get_role(int(role_id)) if role_id else None
            if not role or role >= bot_member.top_role:
                continue
            try:
                if role == desired_role and role not in member.roles:
                    await member.add_roles(role, reason="Meow milestone reached")
                elif role != desired_role and role in member.roles:
                    await member.remove_roles(role, reason="Meow milestone role updated")
            except discord.HTTPException:
                log.warning("Could not update meow milestone role %s in guild %s", key, member.guild.id)

    async def _sync_meowking(self, guild: discord.Guild, *, candidate_id: int | None = None,
                             candidate_total: int | None = None):
        config = self.bot.store.data.get("meow_role_config", {}).get(str(guild.id), {})
        role_ids = config.get("roles", {}) if isinstance(config, dict) else {}
        king_role = guild.get_role(int(role_ids.get("king", 0))) if role_ids.get("king") else None
        bot_member = guild.me
        if not king_role or not bot_member or king_role >= bot_member.top_role:
            return
        old_king_id = config.get("king_id")
        # Most meows do not change the #1 spot. Keep the known leader count in
        # memory and avoid a leaderboard SELECT unless a member can overtake it.
        if candidate_id is not None and candidate_total is not None and old_king_id is not None:
            known_king_count = int(config.get("king_count", 0) or 0)
            if int(candidate_id) == int(old_king_id):
                config["king_count"] = int(candidate_total)
                return
            if int(candidate_total) <= known_king_count:
                return
        leaders = await self.bot.store.meow_leaderboard(1)
        new_king_id = leaders[0][0] if leaders else None
        new_king_count = leaders[0][1] if leaders else 0
        old_member = guild.get_member(int(old_king_id)) if old_king_id else None
        new_member = guild.get_member(int(new_king_id)) if new_king_id else None
        if old_member is None and old_king_id:
            try:
                old_member = await guild.fetch_member(int(old_king_id))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                old_member = None
        if new_member is None and new_king_id:
            try:
                new_member = await guild.fetch_member(int(new_king_id))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                new_member = None
        if old_king_id == new_king_id and (new_king_id is None or (new_member and king_role in new_member.roles)):
            return
        try:
            if old_member and king_role in old_member.roles:
                await old_member.remove_roles(king_role, reason="Meow leaderboard leader changed")
            if new_member and king_role not in new_member.roles:
                await new_member.add_roles(king_role, reason="Current #1 on the meow leaderboard")
            config["king_id"] = new_king_id
            config["king_count"] = int(new_king_count)
            await self.bot.store.save()
        except discord.HTTPException:
            log.warning("Could not update meowking role in guild %s", guild.id)

    @commands.command(name="meowrolessetup")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_roles=True)
    @commands.bot_has_guild_permissions(manage_roles=True)
    async def meowrolessetup(self, ctx: commands.Context):
        guild = ctx.guild
        config = self.bot.store.data.setdefault("meow_role_config", {}).setdefault(str(guild.id), {"roles": {}})
        role_map = config.setdefault("roles", {})
        created, existing = [], []
        for key, (name, color) in MEOW_ROLE_SPECS.items():
            role = guild.get_role(int(role_map.get(key, 0))) if role_map.get(key) else None
            role = role or discord.utils.get(guild.roles, name=name)
            if role is None:
                try:
                    role = await guild.create_role(name=name, colour=discord.Colour(color), mentionable=False,
                                                   reason="PVPClub Empire meow role setup")
                    created.append(name)
                except discord.HTTPException:
                    log.exception("Could not create meow role %s", name)
                    continue
            else:
                existing.append(name)
            role_map[key] = role.id
        await self.bot.store.save()
        await self._sync_meowking(guild)
        detail = []
        if created:
            detail.append("Created: " + ", ".join(f"`{x}`" for x in created))
        if existing:
            detail.append("Already existed: " + ", ".join(f"`{x}`" for x in existing))
        detail.append("The `Meow` role is assigned only when a member sends exactly `meow`.")
        detail.append("`meowking` is assigned to the current #1 lifetime meower in this bot.")
        detail.append("Move the bot's highest role above these roles if it cannot assign them.")
        await ctx.reply("🐾 **Meow roles configured**\n" + "\n".join(detail), mention_author=False)

    @meowrolessetup.error
    async def meowrolessetup_error(self, ctx: commands.Context, error: commands.CommandError):
        if isinstance(error, commands.MissingPermissions):
            await ctx.reply("You need Manage Roles to run this setup.", mention_author=False)
        elif isinstance(error, commands.BotMissingPermissions):
            await ctx.reply("I need Manage Roles. Move my bot role above the roles I should manage.", mention_author=False)
        else:
            log.exception("?meowrolessetup failed", exc_info=error)
            await ctx.reply("I couldn't finish the meow role setup.", mention_author=False)

    @commands.command(name="suggestsetup")
    @commands.guild_only()
    @commands.check_any(
        commands.has_guild_permissions(manage_messages=True),
        commands.has_guild_permissions(manage_guild=True),
    )
    async def suggestsetup(self, ctx: commands.Context, channel: discord.TextChannel):
        perms = channel.permissions_for(ctx.guild.me)
        if not perms.send_messages or not perms.embed_links:
            await ctx.reply("I need Send Messages and Embed Links in that channel.", mention_author=False)
            return
        self.bot.store.data.setdefault("suggestion_channels", {})[str(ctx.guild.id)] = channel.id
        await self.bot.store.save()
        await ctx.reply(f"✅ Members can now use `/suggest` to post suggestions in {channel.mention}. Moderators can approve or reject them.", mention_author=False)

    @commands.command(name="setwelcome")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def setwelcome(self, ctx: commands.Context, channel: discord.TextChannel):
        perms = channel.permissions_for(ctx.guild.me)
        if not perms.send_messages or not perms.embed_links:
            await ctx.reply("I need Send Messages and Embed Links in that channel.", mention_author=False)
            return
        self.bot.store.data.setdefault("welcome_channels", {})[str(ctx.guild.id)] = channel.id
        await self.bot.store.save()
        await ctx.reply(f"✅ Welcome messages will be sent in {channel.mention}.", mention_author=False)

    @commands.command(name="autorole")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_roles=True)
    @commands.bot_has_guild_permissions(manage_roles=True)
    async def autorole(self, ctx: commands.Context, role: discord.Role):
        bot_member = ctx.guild.me
        if role.is_default() or role.managed or not bot_member or role >= bot_member.top_role:
            await ctx.reply("I can't assign that role. Check that it is not managed and is below my highest role.", mention_author=False)
            return
        self.bot.store.data.setdefault("autoroles", {})[str(ctx.guild.id)] = role.id
        await self.bot.store.save()
        await ctx.reply(f"✅ New members will receive {role.mention}.", mention_author=False, allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="logssetup")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def logssetup(self, ctx: commands.Context, channel: discord.TextChannel):
        perms = channel.permissions_for(ctx.guild.me)
        if not perms.view_channel or not perms.send_messages or not perms.embed_links:
            await ctx.reply("I need View Channel, Send Messages and Embed Links in that channel.", mention_author=False)
            return
        self.bot.store.data.setdefault("logs_channels", {})[str(ctx.guild.id)] = channel.id
        await self.bot.store.save()
        await ctx.reply(f"✅ General server logs will be sent to {channel.mention}.", mention_author=False)

    @commands.command(name="setmodlog")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def setmodlog(self, ctx: commands.Context, channel: discord.TextChannel):
        perms = channel.permissions_for(ctx.guild.me)
        if not perms.view_channel or not perms.send_messages or not perms.embed_links:
            await ctx.reply("I need View Channel, Send Messages and Embed Links in that channel.", mention_author=False)
            return
        self.bot.store.data.setdefault("modlog_channels", {})[str(ctx.guild.id)] = channel.id
        await self.bot.store.save()
        await ctx.reply(f"🛡️ Moderation logs will now be sent to {channel.mention}.", mention_author=False)

    @commands.command(name="storage")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def storage(self, ctx: commands.Context):
        """Show real database usage; quota is configured from the user's Neon plan."""
        try:
            stats = await self.bot.store.storage_stats()
        except Exception:
            log.exception("Could not read database storage stats")
            await ctx.reply("I couldn't read database storage right now. Check the database connection.", mention_author=False)
            return
        size_bytes = int(stats.get("bytes", 0))
        size_mb = size_bytes / (1024 * 1024)
        limit_mb = stats.get("limit_mb")
        usage = stats.get("usage_percent")
        lines = [
            f"**Backend:** `{stats.get('backend', 'unknown')}`",
            f"**Database size:** `{size_mb:.2f} MiB`",
            f"**Persistent:** `{'Yes' if stats.get('persistent') else 'No'}`",
            f"**Connection healthy:** `{'Yes' if stats.get('healthy') else 'No'}`",
        ]
        if limit_mb:
            lines.append(f"**Configured quota:** `{limit_mb:,} MiB` ({usage:.1f}% used)")
            if usage >= 95:
                lines.append("⚠️ **Critical:** database is near the configured quota. Review Neon usage and retention.")
            elif usage >= 80:
                lines.append("⚠️ Database usage has passed 80% of the configured quota.")
        else:
            lines.append("**Configured quota:** Not set. Add `DATABASE_STORAGE_LIMIT_MB` using the limit shown in your database plan to enable usage percentages.")
        lines.append("Counts and XP use compact per-user rows; individual message contents are not stored for meow/XP tracking.")
        await ctx.reply(embed=make_embed("🗄️ PVPClub Empire storage", "\n".join(lines), 0x55DDFB), mention_author=False)

    @commands.command(name="birthdaysetup")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def birthdaysetup(self, ctx: commands.Context, channel: discord.TextChannel):
        perms = channel.permissions_for(ctx.guild.me)
        if not perms.send_messages or not perms.embed_links:
            await ctx.reply("I need Send Messages and Embed Links in that channel.", mention_author=False)
            return
        self.bot.store.data.setdefault("birthday_channels", {})[str(ctx.guild.id)] = channel.id
        await self.bot.store.save()
        await ctx.reply(f"🎂 Birthday announcements will be posted in {channel.mention}.", mention_author=False)

    @app_commands.command(name="role-create", description="Create a new server role.")
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(manage_roles=True)
    @app_commands.checks.bot_has_permissions(manage_roles=True)
    @app_commands.describe(
        name="Name for the new role",
        colour="Optional hex colour, for example #5865F2",
        hoist="Show members with this role separately in the member list",
        mentionable="Allow members to mention this role",
    )
    async def role_create(
        self,
        interaction: discord.Interaction,
        name: app_commands.Range[str, 1, 100],
        colour: str | None = None,
        hoist: bool = False,
        mentionable: bool = False,
    ):
        guild = interaction.guild
        actor = interaction.user
        if guild is None or not isinstance(actor, discord.Member):
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return
        if guild.me is None:
            await interaction.response.send_message("I couldn't verify the bot's role hierarchy.", ephemeral=True)
            return
        parsed_colour = discord.Colour.default()
        if colour:
            raw = colour.strip().removeprefix("#")
            if len(raw) != 6:
                await interaction.response.send_message("Use a six-digit hex colour, for example #5865F2.", ephemeral=True)
                return
            try:
                parsed_colour = discord.Colour(int(raw, 16))
            except ValueError:
                await interaction.response.send_message("That colour isn't valid. Use a hex value such as #5865F2.", ephemeral=True)
                return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            role = await guild.create_role(
                name=name.strip(),
                colour=parsed_colour,
                hoist=hoist,
                mentionable=mentionable,
                permissions=discord.Permissions.none(),
                reason=f"Created by {actor} ({actor.id}) using /role-create",
            )
        except discord.Forbidden:
            await interaction.followup.send("I can't create roles. Check my Manage Roles permission and role hierarchy.", ephemeral=True)
            return
        except discord.HTTPException:
            log.exception("Could not create role in guild %s", guild.id)
            await interaction.followup.send("Discord couldn't create that role. Please try again.", ephemeral=True)
            return
        await interaction.followup.send(
            f"Created {role.mention} ({role.id}).\n"
            f"Colour: #{role.colour.value:06X} • Hoisted: {hoist} • Mentionable: {mentionable}\n"
            "The role starts with no special permissions.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @app_commands.command(name="role-delete", description="Delete a server role after confirmation.")
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(manage_roles=True)
    @app_commands.checks.bot_has_permissions(manage_roles=True)
    @app_commands.describe(role="The role to delete")
    async def role_delete(self, interaction: discord.Interaction, role: discord.Role):
        guild = interaction.guild
        actor = interaction.user
        if guild is None or not isinstance(actor, discord.Member):
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return
        if role.is_default() or role.managed:
            await interaction.response.send_message("That role is managed by Discord or is the @everyone role and cannot be deleted here.", ephemeral=True)
            return
        if guild.me is None or role >= guild.me.top_role:
            await interaction.response.send_message("My highest role must be above the role you want to delete.", ephemeral=True)
            return
        if not actor.guild_permissions.administrator and role >= actor.top_role:
            await interaction.response.send_message("You can only delete roles below your highest role.", ephemeral=True)
            return
        view = RoleDeleteConfirmView(requester_id=actor.id, role=role)
        await interaction.response.send_message(
            f"Are you sure you want to permanently delete {role.name}? Members will lose this role and its permissions. This cannot be undone.",
            view=view,
            ephemeral=True,
        )
        await view.wait()
        if view.result is not True:
            if view.result is None:
                for child in view.children:
                    child.disabled = True
                try:
                    await interaction.edit_original_response(content="Confirmation expired. The role was not deleted.", view=view)
                except discord.HTTPException:
                    pass
            return
        fresh_role = guild.get_role(role.id)
        fresh_actor = guild.get_member(actor.id)
        if fresh_role is None:
            await interaction.followup.send("That role no longer exists.", ephemeral=True)
            return
        if fresh_role.is_default() or fresh_role.managed or guild.me is None or fresh_role >= guild.me.top_role:
            await interaction.followup.send("The role can no longer be safely deleted.", ephemeral=True)
            return
        if fresh_actor is None or (not fresh_actor.guild_permissions.administrator and fresh_role >= fresh_actor.top_role):
            await interaction.followup.send("Your permissions or role hierarchy changed. Nothing was deleted.", ephemeral=True)
            return
        try:
            await fresh_role.delete(reason=f"Deleted by {actor} ({actor.id}) using /role-delete")
        except discord.Forbidden:
            await interaction.followup.send("I can't delete that role. Check my Manage Roles permission and role hierarchy.", ephemeral=True)
            return
        except discord.HTTPException:
            log.exception("Could not delete role %s in guild %s", role.id, guild.id)
            await interaction.followup.send("Discord couldn't delete that role. Please try again.", ephemeral=True)
            return
        await interaction.followup.send(f"Deleted role {role.name}.", ephemeral=True)

    @app_commands.command(name="suggest", description="Submit a suggestion to the server's suggestion channel.")
    @app_commands.guild_only()
    async def suggest(self, interaction: discord.Interaction, suggestion: app_commands.Range[str, 10, 1500]):
        channel_id = self.bot.store.data.get("suggestion_channels", {}).get(str(interaction.guild_id))
        channel = interaction.guild.get_channel(int(channel_id)) if channel_id else None
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message("Suggestions aren't configured yet. Ask a moderator to run `?suggestsetup #channel`.", ephemeral=True)
            return
        e = make_embed("💡 New community suggestion", suggestion.strip(), 0x55DDFB)
        e.add_field(name="Suggested by", value=f"{interaction.user.mention} (`{interaction.user.id}`)", inline=False)
        e.set_footer(text="PVPClub Empire • moderators can approve or reject below")
        try:
            message = await channel.send(embed=e, view=SuggestionReviewView(), allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            await interaction.response.send_message("I couldn't post the suggestion. Check my channel permissions.", ephemeral=True)
            return
        await interaction.response.send_message(f"Your suggestion was submitted in {channel.mention}.", ephemeral=True)

    @app_commands.command(name="meowstreak", description="View your current and best daily meow streak.")
    @app_commands.guild_only()
    async def meowstreak(self, interaction: discord.Interaction, member: discord.Member | None = None):
        target = member or interaction.user
        value = await self.bot.store.get_meow_streak(interaction.guild_id, target.id)
        e = make_embed("🔥 Meow streak", f"**Member:** {target.mention}\n**Current streak:** {value['current']} days\n**Best streak:** {value['best']} days\n\nA streak advances once per UTC day when the member sends exactly `meow`.")
        e.set_thumbnail(url=target.display_avatar.url)
        await interaction.response.send_message(embed=e)

    @app_commands.command(name="birthday", description="Set or view your server birthday (year is not stored).")
    @app_commands.guild_only()
    async def birthday(self, interaction: discord.Interaction,
                       month: app_commands.Range[int, 1, 12] | None = None,
                       day: app_commands.Range[int, 1, 31] | None = None):
        key = f"{interaction.guild_id}:{interaction.user.id}"
        if month is None and day is None:
            value = await self.bot.store.get_birthday(interaction.guild_id, interaction.user.id)
            if not value:
                await interaction.response.send_message("You haven't set a birthday yet. Use `/birthday month day`.", ephemeral=True)
                return
            await interaction.response.send_message(f"🎂 Your saved birthday is **{int(value['day']):02d}-{int(value['month']):02d}**. Your birth year is not stored.", ephemeral=True)
            return
        if month is None or day is None:
            await interaction.response.send_message("Provide both month and day, for example `/birthday 5 23`.", ephemeral=True)
            return
        try:
            datetime(2000, month, day)
        except ValueError:
            await interaction.response.send_message("That date doesn't exist. Check the month and day.", ephemeral=True)
            return
        await self.bot.store.set_birthday(interaction.guild_id, interaction.user.id, month, day)
        await interaction.response.send_message(f"🎂 Saved your birthday as **{day:02d}-{month:02d}**. I won't store your birth year.", ephemeral=True)

    @app_commands.command(name="birthdayremove", description="Remove your saved server birthday.")
    @app_commands.guild_only()
    async def birthdayremove(self, interaction: discord.Interaction):
        await self.bot.store.remove_birthday(interaction.guild_id, interaction.user.id)
        await interaction.response.send_message("Your saved birthday was removed.", ephemeral=True)

    @tasks.loop(minutes=30)
    async def birthday_watcher(self):
        now = datetime.now(timezone.utc)
        for guild_id, user_id in await self.bot.store.due_birthdays(now.month, now.day, now.year):
            guild = self.bot.get_guild(guild_id)
            if not guild:
                continue
            channel_id = self.bot.store.data.get("birthday_channels", {}).get(str(guild_id))
            channel = guild.get_channel(int(channel_id)) if channel_id else None
            if not isinstance(channel, discord.TextChannel):
                continue
            member = guild.get_member(user_id)
            if member is None:
                try:
                    member = await guild.fetch_member(user_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    # Don't mark it announced; the member might become fetchable later today.
                    continue
            try:
                e = make_embed("🎂 Happy birthday!", f"Everyone wish {member.mention} a very happy birthday! We hope you have a great day and an excellent year ahead.")
                e.set_thumbnail(url=member.display_avatar.url)
                await channel.send(embed=e, allowed_mentions=discord.AllowedMentions(users=[member]))
                await self.bot.store.mark_birthday_announced(guild_id, user_id, now.year)
            except discord.HTTPException:
                log.exception("Could not announce birthday for %s in guild %s", user_id, guild_id)

    @birthday_watcher.before_loop
    async def before_birthday_watcher(self):
        await self.bot.wait_until_ready()

    @tasks.loop(hours=6)
    async def storage_watcher(self):
        """Warn staff before a configured database quota is reached.

        Set DATABASE_STORAGE_LIMIT_MB to the real limit shown by the database plan.
        No plan limit is guessed or hardcoded.
        """
        try:
            stats = await self.bot.store.storage_stats()
        except Exception:
            log.exception("Could not check database storage quota")
            return
        usage = stats.get("usage_percent")
        if usage is None:
            return  # No configured quota: /storage still reports absolute usage.
        bucket = 95 if usage >= 95 else 80 if usage >= 80 else 0
        meta = self.bot.store.data.setdefault("storage_meta", {})
        previous = int(meta.get("alert_bucket", 0) or 0)
        if bucket == 0:
            if previous != 0:
                meta["alert_bucket"] = 0
                await self.bot.store.save()
            return
        if bucket <= previous:
            return
        meta["alert_bucket"] = bucket
        try:
            await self.bot.store.save()
        except Exception:
            # Still try to deliver the warning even if the database is already close to full.
            log.exception("Could not persist the storage alert state")
        size_mb = stats["bytes"] / (1024 * 1024)
        level = "critical" if bucket == 95 else "warning"
        message = (
            f"⚠️ **Database storage {level}: {usage:.1f}% used**\n"
            f"Current database size: **{size_mb:.2f} MiB** of configured **{stats['limit_mb']:,} MiB**.\n"
            "Review the database provider's usage panel and remove data only after backing it up."
        )
        for guild in self.bot.guilds:
            channel_id = (self.bot.store.data.get("logs_channels", {}).get(str(guild.id))
                          or self.bot.store.data.get("modlog_channels", {}).get(str(guild.id)))
            channel = guild.get_channel(int(channel_id)) if channel_id else None
            if isinstance(channel, discord.TextChannel):
                try:
                    await channel.send(message, allowed_mentions=discord.AllowedMentions.none())
                except discord.HTTPException:
                    log.warning("Could not post storage alert in guild %s", guild.id)

    @storage_watcher.before_loop
    async def before_storage_watcher(self):
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        security = self.bot.get_cog("SecurityCog")
        quarantined = False
        if security:
            try:
                quarantined = bool(await security.handle_member_join(member))
            except Exception:
                log.exception("Security join handling failed for member %s in guild %s", member.id, member.guild.id)
                quarantined = True
                try:
                    await security.owner_alert(
                        member.guild,
                        "Join security handler failed",
                        f"Could not safely process new member {member} ({member.id}). Autoroles and welcome messages were skipped.",
                    )
                except Exception:
                    log.exception("Could not notify the owner about a join-security failure.")
                should_fail_closed = False
                if not member.bot:
                    try:
                        cfg = security.raid_config(member.guild.id)
                        recent_joins = security.join_windows.get(member.guild.id, ())
                        should_fail_closed = bool(
                            cfg.get("active")
                            or (cfg.get("enabled") and len(recent_joins) >= max(1, int(cfg.get("threshold", 10)) - 1))
                        )
                    except Exception:
                        should_fail_closed = False
                if should_fail_closed:
                    try:
                        await member.kick(reason="PVPClub Empire could not safely enforce join security")
                    except discord.HTTPException:
                        log.exception("Could not fail-closed remove member %s after security handler failure", member.id)
        if member.bot:
            await self._sync_meowking(member.guild)
            await self._log(member.guild, "Member joined", f"{member.mention} (\u0060{member.id}\u0060) joined the server.", member)
            return

        role_id = self.bot.store.data.get("autoroles", {}).get(str(member.guild.id))
        if role_id and not quarantined and member.guild.me and member.guild.me.guild_permissions.manage_roles:
            role = member.guild.get_role(int(role_id))
            if role and role < member.guild.me.top_role:
                try:
                    await member.add_roles(role, reason="PVPClub Empire automatic join role")
                except discord.HTTPException:
                    log.warning("Could not assign autorole in guild %s", member.guild.id)
        channel_id = self.bot.store.data.get("welcome_channels", {}).get(str(member.guild.id))
        channel = member.guild.get_channel(int(channel_id)) if channel_id else None
        if not quarantined and isinstance(channel, discord.TextChannel):
            e = make_embed("👋 Welcome!", f"Welcome {member.mention} to **{member.guild.name}**!\n\nPlease read the server rules, explore the channels, and enjoy your stay.")
            e.set_thumbnail(url=member.display_avatar.url)
            try:
                await channel.send(embed=e, allowed_mentions=discord.AllowedMentions(users=[member]))
            except discord.HTTPException:
                log.exception("Could not send welcome message in guild %s", member.guild.id)
        await self._sync_meowking(member.guild)
        await self._log(member.guild, "Member joined", f"{member.mention} (`{member.id}`) joined the server.", member)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        security = self.bot.get_cog("SecurityCog")
        if security:
            try:
                await security.handle_member_leave(member)
            except Exception:
                log.exception("Could not clean up security state for departing member %s", member.id)
        await self._log(member.guild, "Member left", f"{member} (`{member.id}`) left the server.", member)
        await self._sync_meowking(member.guild)

    @commands.Cog.listener()
    async def on_message_delete(self, message: discord.Message):
        if message.guild and not message.author.bot:
            # on_message_delete provides cached message content when Discord.py has
            # the message in its cache. Never store message bodies permanently.
            content = (message.content or "").strip()
            visible_content = discord.utils.escape_markdown(content) if content else "*No text content (possibly an attachment, embed, or uncached message).*"
            if len(visible_content) > 2500:
                visible_content = visible_content[:2497] + "..."
            attachment_lines = [
                f"• {discord.utils.escape_markdown(item.filename)} ({item.url})"
                for item in message.attachments[:5]
            ]
            attachment_text = "\n".join(attachment_lines) if attachment_lines else "None"
            await self._log(
                message.guild,
                "Message deleted",
                f"**Author:** {message.author} (`{message.author.id}`)\n"
                f"**Channel:** {message.channel.mention}\n"
                f"**Message ID:** `{message.id}`\n"
                f"**Deleted content:**\n{visible_content}\n\n"
                f"**Attachments:**\n{attachment_text}",
            )

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message):
        if before.guild and not before.author.bot and (
            before.content != after.content or before.attachments != after.attachments or before.embeds != after.embeds
        ):
            old_content = discord.utils.escape_markdown((before.content or "").strip()) or "*Empty*"
            new_content = discord.utils.escape_markdown((after.content or "").strip()) or "*Empty*"
            if len(old_content) > 1500:
                old_content = old_content[:1497] + "..."
            if len(new_content) > 1500:
                new_content = new_content[:1497] + "..."
            await self._log(
                before.guild,
                "Message edited",
                f"**Author:** {before.author} (`{before.author.id}`)\n"
                f"**Channel:** {before.channel.mention}\n"
                f"**Message ID:** `{after.id}`\n"
                f"**Before:**\n{old_content}\n\n"
                f"**After:**\n{new_content}\n"
                f"**Attachments:** {len(before.attachments)} → {len(after.attachments)}",
            )

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if before.nick != after.nick:
            await self._log(after.guild, "Nickname updated", f"{after.mention}\n**Before:** {before.nick or before.name}\n**After:** {after.nick or after.name}", after)
        before_roles = {r.id: r for r in before.roles}
        after_roles = {r.id: r for r in after.roles}
        added = [r.mention for rid, r in after_roles.items() if rid not in before_roles and not r.is_default()]
        removed = [r.name for rid, r in before_roles.items() if rid not in after_roles and not r.is_default()]
        if added or removed:
            text = f"{after.mention}\n**Added:** {', '.join(added) or 'None'}\n**Removed:** {', '.join(removed) or 'None'}"
            await self._log(after.guild, "Member roles updated", text, after)

    @commands.Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user: discord.User):
        await self._log(guild, "Member banned", f"{user} (`{user.id}`) was banned.")

    @commands.Cog.listener()
    async def on_member_unban(self, guild: discord.Guild, user: discord.User):
        await self._log(guild, "Member unbanned", f"{user} (`{user.id}`) was unbanned.")

    async def _log(self, guild: discord.Guild, title: str, description: str, member: discord.Member | None = None):
        channel_id = self.bot.store.data.get("logs_channels", {}).get(str(guild.id))
        channel = guild.get_channel(int(channel_id)) if channel_id else None
        if not isinstance(channel, discord.TextChannel):
            return
        e = make_embed(f"📋 {title}", description[:3800], 0x5865F2)
        if member:
            e.set_thumbnail(url=member.display_avatar.url)
        e.timestamp = discord.utils.utcnow()
        try:
            await channel.send(embed=e, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.exception("Could not send logs channel entry in guild %s", guild.id)


async def setup(bot):
    await bot.add_cog(CommunityCog(bot))
    bot.add_view(SuggestionReviewView())
