from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands, tasks

log = logging.getLogger("pvpclub-empire.fban")
COUNTDOWN_SECONDS = 30
APPEAL_SECONDS = 10
ANIMATION_INTERVAL = 1.5
BAR_WIDTH = 20
SESSION_KEY = "fban_sessions"
ROLE_KEY = "fban_role_ids"


def _progress(remaining: int) -> str:
    filled = max(0, min(BAR_WIDTH, round(BAR_WIDTH * remaining / COUNTDOWN_SECONDS)))
    return f"{'█' * filled}{'░' * (BAR_WIDTH - filled)}  {round(filled / BAR_WIDTH * 100)}%"


def _countdown_embed(member: discord.Member, session: dict[str, Any], now: float) -> discord.Embed:
    remaining = max(0, int(session["countdown_until"] - now + 0.999))
    elapsed = COUNTDOWN_SECONDS - remaining
    if elapsed < 5:
        status = "ACCOUNT FLAGGED"
    elif elapsed < 10:
        status = "SECURITY VIOLATION DETECTED"
    elif elapsed < 16:
        status = "ROLES REMOVED"
    elif elapsed < 22:
        status = "ACCESS REVIEW IN PROGRESS"
    elif elapsed < 27:
        status = "MODERATION REVIEW COMPLETE"
    else:
        status = "REMOVAL ACTION QUEUED"
    embed = discord.Embed(
        title="🚨 PVPClub Empire • Security Enforcement",
        description=(
            f"**{member.mention} is getting banned in 30 seconds.**\n"
            f"**Reference:** PC-{session['case_id']}\n"
            f"**Reason:** {discord.utils.escape_markdown(session['reason'])}\n\n"
            f"**Status:** {status}\n"
            f"**Scheduled action:** <t:{int(session['countdown_until'])}:R>\n"
            f"**Time remaining:** **{remaining}s**\n\n"
            f"**{_progress(remaining)}**"
        ),
        color=discord.Color.from_rgb(190, 43, 57),
        timestamp=discord.utils.utcnow(),
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.set_footer(text="PVPClub Empire • Security Operations")
    return embed


def _completed_embed(user_id: int, session: dict[str, Any], manual: bool) -> discord.Embed:
    who = f"<@{user_id}>"
    detail = "Your request was processed immediately." if manual else "The review window expired and access was restored automatically."
    embed = discord.Embed(
        title="✅ PVPClub Empire • ACCESS RESTORED",
        description=(
            f"**{who}** has successfully returned to PVPClub Empire.\n\n"
            "All available original roles and member-specific channel permissions have been restored.\n\n"
            "**Status:** CLEARED\n"
            f"**Reference:** PC-{session['case_id']}\n\n"
            f"{detail} Welcome back — that was a close one."
        ),
        color=discord.Color.from_rgb(72, 190, 132),
        timestamp=discord.utils.utcnow(),
    )
    embed.set_footer(text="PVPClub Empire • Security Operations")
    return embed


class UnbanRequestView(discord.ui.View):
    def __init__(self, cog: "FbanCog", guild_id: int, user_id: int):
        super().__init__(timeout=None)
        self.cog = cog
        self.guild_id = guild_id
        self.user_id = user_id
        button = discord.ui.Button(
            label="Request Unban",
            style=discord.ButtonStyle.success,
            emoji="🔓",
            custom_id=f"pvpce:unban-request:{guild_id}:{user_id}",
        )
        button.callback = self.request_unban
        self.add_item(button)

    async def request_unban(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This request belongs to another member.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        success = await self.cog.restore_session(self.guild_id, self.user_id, manual=True)
        if success:
            await interaction.followup.send("Your access has been restored. Welcome back!", ephemeral=True)
        else:
            await interaction.followup.send(
                "Your request was received, but restoration is still being retried. Staff have been notified.",
                ephemeral=True,
            )


class FbanCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._locks: dict[str, asyncio.Lock] = {}
        self._registered_views: set[str] = set()

    def _sessions(self) -> dict[str, dict[str, Any]]:
        data = self.bot.store.data.setdefault(SESSION_KEY, {})
        return data if isinstance(data, dict) else {}

    def _key(self, guild_id: int, user_id: int) -> str:
        return f"{guild_id}:{user_id}"

    def _lock(self, key: str) -> asyncio.Lock:
        return self._locks.setdefault(key, asyncio.Lock())

    async def cog_load(self):
        for key, session in list(self._sessions().items()):
            if session.get("stage") in {"restricted", "restricting"} and session.get("appeal_message_id"):
                try:
                    guild_id, user_id = (int(part) for part in key.split(":", 1))
                    self._register_view(guild_id, user_id, int(session["appeal_message_id"]))
                except (TypeError, ValueError):
                    log.exception("Could not restore a persistent access-request button for %s", key)
        self.worker.start()

    def cog_unload(self):
        self.worker.cancel()

    def _register_view(self, guild_id: int, user_id: int, message_id: int | None = None):
        key = self._key(guild_id, user_id)
        if key in self._registered_views:
            return
        self.bot.add_view(UnbanRequestView(self, guild_id, user_id), message_id=message_id)
        self._registered_views.add(key)

    async def _save(self):
        await self.bot.store.save()

    async def _ensure_roles(self, guild: discord.Guild) -> dict[str, discord.Role]:
        role_map = self.bot.store.data.setdefault(ROLE_KEY, {})
        stored = role_map.get(str(guild.id), {}) if isinstance(role_map, dict) else {}
        names = {
            "restricted": ("Under Review", discord.Color.from_rgb(105, 110, 120)),
            "red": ("Review Red", discord.Color.from_rgb(235, 55, 70)),
            "blue": ("Review Blue", discord.Color.from_rgb(55, 125, 245)),
        }
        result: dict[str, discord.Role] = {}
        for key, (name, colour) in names.items():
            role_id = stored.get(key) if isinstance(stored, dict) else None
            role = guild.get_role(int(role_id)) if role_id else None
            if role is None:
                role = discord.utils.get(guild.roles, name=name)
            if role is None:
                role = await guild.create_role(
                    name=name, colour=colour, permissions=discord.Permissions.none(),
                    hoist=False, mentionable=False,
                    reason="Create temporary security presentation roles",
                )
            elif role.colour != colour:
                await role.edit(colour=colour, reason="Keep security presentation role styling consistent")
            result[key] = role
        role_map[str(guild.id)] = {key: role.id for key, role in result.items()}
        await self._save()
        return result

    def _staff_overwrites(self, guild: discord.Guild) -> dict[Any, discord.PermissionOverwrite]:
        overwrites: dict[Any, discord.PermissionOverwrite] = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False)
        }
        for role in guild.roles:
            if role.is_default() or role.managed:
                continue
            perms = role.permissions
            if perms.administrator or perms.manage_guild or perms.manage_channels or perms.moderate_members or perms.manage_messages:
                overwrites[role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
        return overwrites

    async def _get_appeal_channel(self, guild: discord.Guild, session: dict[str, Any]) -> discord.TextChannel:
        existing_id = session.get("appeal_channel_id")
        channel = guild.get_channel(int(existing_id)) if existing_id else None
        if isinstance(channel, discord.TextChannel):
            return channel
        channel = discord.utils.get(guild.text_channels, name="unban-request")
        if channel:
            session["created_appeal_channel"] = False
        else:
            channel = await guild.create_text_channel(
                "unban-request",
                overwrites=self._staff_overwrites(guild),
                topic="Private member access review and unban requests.",
                reason="Create the member access request channel",
            )
            session["created_appeal_channel"] = True
        session["appeal_channel_id"] = channel.id
        await self._save()
        return channel

    async def _announce(self, guild: discord.Guild, session: dict[str, Any], member: discord.Member):
        channel = guild.get_channel(int(session["announcement_channel_id"]))
        if not isinstance(channel, discord.TextChannel):
            raise RuntimeError("The announcement channel is no longer available.")
        message = await channel.send(embed=_countdown_embed(member, session, time.time()), allowed_mentions=discord.AllowedMentions.none())
        session["announcement_message_id"] = message.id
        await self._save()

    async def _edit_announcement(self, guild: discord.Guild, session: dict[str, Any], embed: discord.Embed):
        channel_id = session.get("announcement_channel_id")
        message_id = session.get("announcement_message_id")
        channel = guild.get_channel(int(channel_id)) if channel_id else None
        if not isinstance(channel, discord.TextChannel) or not message_id:
            return
        try:
            message = await channel.fetch_message(int(message_id))
            await message.edit(embed=embed, view=None)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            log.warning("Could not update enforcement announcement %s", session.get("case_id"), exc_info=True)

    async def _apply_countdown_roles(self, member: discord.Member, roles: dict[str, discord.Role]):
        retained_managed = [role for role in member.roles if role.managed]
        await member.edit(roles=retained_managed + [roles["restricted"]], reason="Temporary security review")
        await member.add_roles(roles["red"], reason="Begin security status animation")

    async def _roles_from_session(self, guild: discord.Guild, session: dict[str, Any]) -> dict[str, discord.Role] | None:
        ids = session.get("temporary_role_ids", {})
        roles = {key: guild.get_role(int(value)) for key, value in ids.items()}
        if any(roles.get(key) is None for key in ("restricted", "red", "blue")):
            return None
        return roles  # type: ignore[return-value]

    async def _animate(self, guild: discord.Guild, member: discord.Member, session: dict[str, Any]):
        if time.time() >= float(session["countdown_until"]):
            return
        roles = await self._roles_from_session(guild, session)
        if not roles:
            return
        step = int((time.time() - float(session["started_at"])) / ANIMATION_INTERVAL)
        desired = roles["red"] if step % 2 == 0 else roles["blue"]
        other = roles["blue"] if desired.id == roles["red"].id else roles["red"]
        current = guild.get_member(member.id)
        if current is None:
            return
        try:
            if desired not in current.roles:
                await current.add_roles(desired, reason="Security status animation")
            if other in current.roles:
                await current.remove_roles(other, reason="Security status animation")
        except discord.HTTPException:
            log.warning("Could not update security status colour for %s", member.id, exc_info=True)

    async def _begin_restriction(self, guild: discord.Guild, member: discord.Member, session: dict[str, Any]):
        appeal = await self._get_appeal_channel(guild, session)
        visibility = session.setdefault("channel_visibility", {})
        for channel in list(guild.channels):
            if not hasattr(channel, "overwrites_for") or not hasattr(channel, "set_permissions"):
                continue
            cid = str(channel.id)
            if cid in visibility:
                continue
            before = channel.overwrites_for(member)
            is_appeal = channel.id == appeal.id
            visibility[cid] = {
                "before_view": before.view_channel,
                "imposed_view": True if is_appeal else False,
                "created_appeal": bool(session.get("created_appeal_channel") and is_appeal),
            }
        session["stage"] = "restricting"
        await self._save()

        for channel in list(guild.channels):
            record = visibility.get(str(channel.id))
            if not record or not hasattr(channel, "set_permissions"):
                continue
            overwrite = channel.overwrites_for(member)
            expected = record["imposed_view"]
            if overwrite.view_channel == expected:
                continue
            overwrite.view_channel = expected
            await channel.set_permissions(member, overwrite=overwrite, reason="Restrict channel visibility during security review")

        appeal_view = UnbanRequestView(self, guild.id, member.id)
        if not session.get("appeal_message_id"):
            appeal_message = await appeal.send(
                embed=discord.Embed(
                    title="🔒 PvPClub Empire • Ban Appeal",
                    description=(
                        f"{member.mention}, your account access has been restricted.\n\n"
                        "You may submit an immediate unban request using the button below.\n"
                        f"**Automatic resolution:** <t:{int(time.time() + APPEAL_SECONDS)}:R>"
                    ),
                    color=discord.Color.from_rgb(190, 43, 57),
                ),
                view=appeal_view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            session["appeal_message_id"] = appeal_message.id
            self._register_view(guild.id, member.id, appeal_message.id)
            await self._save()
        else:
            self._register_view(guild.id, member.id, int(session["appeal_message_id"]))
        session["stage"] = "restricted"
        session["restore_at"] = time.time() + APPEAL_SECONDS
        await self._save()
        log.info("Member %s entered restricted-access stage in guild %s", member.id, guild.id)

    async def _restore_overwrites(self, guild: discord.Guild, member: discord.Member, session: dict[str, Any]):
        for channel_id, record in list(session.get("channel_visibility", {}).items()):
            channel = guild.get_channel(int(channel_id))
            if channel is None or not hasattr(channel, "overwrites_for") or not hasattr(channel, "set_permissions"):
                continue
            current = channel.overwrites_for(member)
            if current.view_channel is not record.get("imposed_view"):
                continue
            current.view_channel = record.get("before_view")
            if current.is_empty():
                await channel.set_permissions(member, overwrite=None, reason="Restore original member channel permissions")
            else:
                await channel.set_permissions(member, overwrite=current, reason="Restore original member channel permissions")

    async def _clear_appeal_channel(self, guild: discord.Guild, session: dict[str, Any]) -> None:
        channel_id = session.get("appeal_channel_id")
        if not channel_id:
            return
        channel = guild.get_channel(int(channel_id))
        if not isinstance(channel, discord.TextChannel):
            return

        # Do not erase another member's active request if two reviews overlap.
        other_active = any(
            other is not session
            and int(other.get("guild_id", 0)) == guild.id
            and int(other.get("appeal_channel_id") or 0) == channel.id
            and other.get("stage") not in {"completed"}
            for other in self._sessions().values()
        )
        target_id = int(session["user_id"])
        appeal_message_id = int(session.get("appeal_message_id") or 0)
        try:
            if not other_active:
                # This is the dedicated request channel: clear its old conversation after restoration.
                await channel.purge(limit=None, bulk=False, reason="Clear completed member access request")
            else:
                # Preserve any other member's still-active appeal.
                async for message in channel.history(limit=None):
                    if message.id == appeal_message_id or message.author.id == target_id:
                        try:
                            await message.delete(reason="Clear completed member access request")
                        except discord.NotFound:
                            pass
        except (discord.Forbidden, discord.HTTPException):
            log.warning("Could not fully clear access-request channel %s after case %s", channel.id, session.get("case_id"), exc_info=True)

    async def _restore_locked(self, guild: discord.Guild, session: dict[str, Any], manual: bool) -> bool:
        session["stage"] = "restoring"
        session["restore_reason"] = "manual" if manual else "automatic"
        await self._save()
        member = guild.get_member(int(session["user_id"]))
        if member is None:
            try:
                member = await guild.fetch_member(int(session["user_id"]))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                log.exception("Could not fetch member %s for restoration", session["user_id"])
                session["stage"] = "restore_failed"
                await self._save()
                return False
        try:
            await self._restore_overwrites(guild, member, session)
            role_ids = [int(value) for value in session.get("original_role_ids", [])]
            original_roles = [
                role for role_id in role_ids
                if (role := guild.get_role(role_id)) is not None and not role.managed and not role.is_default()
            ]
            temp_ids = {int(value) for value in session.get("temporary_role_ids", {}).values()}
            keep_current = [role for role in member.roles if not role.is_default() and (role.managed or role.id not in temp_ids)]
            combined = {role.id: role for role in original_roles + keep_current}
            await member.edit(roles=list(combined.values()), reason="Restore member after timed security review")
            session["stage"] = "completed"
            session["completed_at"] = time.time()
            await self._save()
            await self._edit_announcement(guild, session, _completed_embed(member.id, session, manual))
            await self._clear_appeal_channel(guild, session)
            log.info("Restored member %s in guild %s", session["user_id"], guild.id)
            return True
        except (discord.Forbidden, discord.HTTPException, RuntimeError):
            log.exception("Restoration failed for member %s in guild %s; it will be retried", session["user_id"], guild.id)
            session["stage"] = "restore_failed"
            session["last_restore_error_at"] = time.time()
            await self._save()
            return False

    async def restore_session(self, guild_id: int, user_id: int, manual: bool = False) -> bool:
        key = self._key(guild_id, user_id)
        async with self._lock(key):
            session = self._sessions().get(key)
            if not session or session.get("stage") == "completed":
                return False
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                return False
            return await self._restore_locked(guild, session, manual)

    async def _process_session(self, key: str, session: dict[str, Any]):
        async with self._lock(key):
            if session.get("stage") == "completed":
                return
            try:
                guild_id, user_id = (int(part) for part in key.split(":", 1))
            except ValueError:
                log.error("Invalid persisted security review key: %s", key)
                return
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                return
            now = time.time()
            member = guild.get_member(user_id)
            if member is None:
                try:
                    member = await guild.fetch_member(user_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    if session.get("stage") in {"countdown", "starting"}:
                        await self._restore_locked(guild, session, False)
                    return
            stage = session.get("stage")
            if stage in {"starting", "countdown"}:
                # A restart can happen after the session was persisted but before role changes finished.
                if stage == "starting":
                    roles = await self._roles_from_session(guild, session)
                    if roles and roles["restricted"] not in member.roles:
                        await self._apply_countdown_roles(member, roles)
                        session["stage"] = "countdown"
                        await self._save()
                if now >= float(session.get("countdown_until", now)):
                    try:
                        roles = await self._roles_from_session(guild, session)
                        if roles:
                            for role in (roles["red"], roles["blue"]):
                                if role in member.roles:
                                    await member.remove_roles(role, reason="End security status animation")
                        await self._begin_restriction(guild, member, session)
                    except (discord.Forbidden, discord.HTTPException, RuntimeError):
                        log.exception("Could not apply restricted access to %s; retrying", user_id)
                    return
                if now >= float(session.get("next_animation_at", 0)):
                    await self._animate(guild, member, session)
                    session["next_animation_at"] = now + ANIMATION_INTERVAL
                if now >= float(session.get("next_embed_at", 0)):
                    await self._edit_announcement(guild, session, _countdown_embed(member, session, now))
                    session["next_embed_at"] = now + 2.0
            elif stage == "restricting":
                try:
                    await self._begin_restriction(guild, member, session)
                except (discord.Forbidden, discord.HTTPException, RuntimeError):
                    log.exception("Restricted-access setup is incomplete for %s; retrying", user_id)
            elif stage == "restricted":
                if now >= float(session.get("restore_at", now)):
                    await self._restore_locked(guild, session, False)
            elif stage in {"restoring", "restore_failed"}:
                await self._restore_locked(guild, session, session.get("restore_reason") == "manual")

    @tasks.loop(seconds=1.0)
    async def worker(self):
        for key, session in list(self._sessions().items()):
            try:
                await self._process_session(key, session)
            except Exception:
                log.exception("Unexpected error processing security review %s", key)

    @worker.before_loop
    async def before_worker(self):
        await self.bot.wait_until_ready()

    @app_commands.command(name="fban", description="Start a timed security enforcement sequence for a member.")
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(moderate_members=True)
    @app_commands.checks.bot_has_permissions(manage_roles=True, manage_channels=True, manage_messages=True)
    @app_commands.describe(member="Member to place under review", reason="Reason shown in the enforcement notice")
    async def fban(self, interaction: discord.Interaction, member: discord.Member, reason: str = "Security review"):
        guild = interaction.guild
        actor = interaction.user
        if guild is None or not isinstance(actor, discord.Member):
            await interaction.response.send_message("This command can only be used in a server.", ephemeral=True)
            return
        if member.id == guild.owner_id or member.id == self.bot.user.id or member.bot:
            await interaction.response.send_message("That member cannot be selected for this action.", ephemeral=True)
            return
        if member.id == actor.id:
            await interaction.response.send_message("You cannot select yourself.", ephemeral=True)
            return
        bot_member = guild.me
        if bot_member is None or member.top_role >= bot_member.top_role:
            await interaction.response.send_message("My highest role must be above the target's highest role.", ephemeral=True)
            return
        if actor.id != guild.owner_id and member.top_role >= actor.top_role:
            await interaction.response.send_message("You can only select members below your highest role.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        key = self._key(guild.id, member.id)
        async with self._lock(key):
            existing = self._sessions().get(key)
            if existing and existing.get("stage") != "completed":
                await interaction.followup.send("This member already has an active security review.", ephemeral=True)
                return
            try:
                roles = await self._ensure_roles(guild)
                if any(role >= bot_member.top_role for role in roles.values()):
                    await interaction.followup.send(
                        "Move the bot's highest role above the temporary security roles, then try again.",
                        ephemeral=True,
                    )
                    return
                now = time.time()
                case_id = str(interaction.id)[-8:]
                session: dict[str, Any] = {
                    "guild_id": guild.id,
                    "user_id": member.id,
                    "moderator_id": actor.id,
                    "reason": reason.strip()[:300] or "Security review",
                    "case_id": case_id,
                    "original_role_ids": [role.id for role in member.roles if not role.is_default()],
                    "original_nick": member.nick,
                    "temporary_role_ids": {key: role.id for key, role in roles.items()},
                    "announcement_channel_id": interaction.channel_id,
                    "announcement_message_id": None,
                    "appeal_channel_id": None,
                    "appeal_message_id": None,
                    "started_at": now,
                    "countdown_until": now + COUNTDOWN_SECONDS,
                    "restore_at": None,
                    "stage": "starting",
                    "channel_visibility": {},
                    "next_animation_at": now,
                    "next_embed_at": now,
                }
                self._sessions()[key] = session
                await self._save()
                try:
                    await self._apply_countdown_roles(member, roles)
                    session["stage"] = "countdown"
                    await self._save()
                    await self._announce(guild, session, member)
                except Exception:
                    log.exception("Could not start security review for %s; restoring immediately", member.id)
                    await self._restore_locked(guild, session, False)
                    await interaction.followup.send(
                        "The security sequence could not be started. Any changes already made are being restored.",
                        ephemeral=True,
                    )
                    return
                await interaction.followup.send(
                    f"Started the 30-second enforcement sequence for {member.mention}. "
                    f"Automatic restoration is scheduled for <t:{int(now + COUNTDOWN_SECONDS + APPEAL_SECONDS)}:R>.",
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except (discord.Forbidden, discord.HTTPException, RuntimeError):
                log.exception("Could not initialize security review")
                await interaction.followup.send(
                    "I could not prepare the required roles or permissions. Check my role hierarchy and Manage Roles/Channels permissions.",
                    ephemeral=True,
                )


async def setup(bot: commands.Bot):
    await bot.add_cog(FbanCog(bot))
