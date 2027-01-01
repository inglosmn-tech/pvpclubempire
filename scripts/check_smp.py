"""Checks for the SMP channels: tier cleanup selection, plugin link, announcements and whitelist."""
from __future__ import annotations

import asyncio
import json
import sys
import time
from collections import deque
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aiohttp
import discord
from aiohttp import web

from extensions import smp

SECRET = "test-secret"
PROFILE = {"name": "Notch", "uuid": "069a79f444e94726a5befca90e38aaf5"}


def check_tier_selection() -> None:
    def category(i, name):
        c = MagicMock(spec=discord.CategoryChannel)
        c.id, c.name = i, name
        return c

    def channel(i, name, parent=None):
        c = MagicMock(spec=discord.TextChannel)
        c.id, c.name, c.category = i, name, parent
        return c

    tiers, tests = category(1, "⚔️ | PVPCLUBTIERS"), category(2, "TEST SESSIONS")
    logs, other = category(3, "🛡️ | PVPCLUBTIERS LOGS"), category(4, "💬 | COMMUNITY")
    items = [
        channel(10, "『🎮』-queues", tiers), channel(11, "『❓』-trivia", tiers), channel(12, "my-own-channel", tiers),
        channel(13, "test-someone", tests), channel(14, "『📁』-ticket-logs", logs), channel(15, "results", other),
        channel(16, "matchmaking", other), channel(17, "aaa", tiers), channel(18, "general", other),
        channel(19, "『🚨』-antiadminabuse", tiers),
    ]
    names = ("HT1", "LT5", "Sword Tester", "Matchmaking Ping", "Admin", "HT6", "Tester")
    roles = [NS(name=n, managed=False) for n in names]
    guild = NS(categories=[tiers, tests, logs, other], channels=[tiers, tests, logs, other, *items], roles=roles)
    channels, categories, found, kept = smp.find_tier_items(
        guild, {"matchmaking_channel_id": 16, "trivia_channel_id": 11})
    assert {c.id for c in channels} == {10, 13, 14, 16}, channels
    assert {c.id for c in categories} == {1, 2, 3}
    assert {r.name for r in found} == {"HT1", "LT5", "Sword Tester", "Matchmaking Ping"}
    assert {c.id for c in kept} == {11, 12, 17, 19}


def make_cog():
    channel = MagicMock(spec=discord.TextChannel)
    channel.send = AsyncMock()
    partial = NS(add_reaction=AsyncMock(), remove_reaction=AsyncMock())
    channel.get_partial_message.return_value = partial
    role = MagicMock(spec=discord.Role)
    role.mention = "<@&7>"
    event_role = MagicMock(spec=discord.Role)
    event_role.mention = "<@&9>"
    guild = NS(id=1, me=object(), get_channel=lambda i: channel if i in (5, 6) else None,
               get_role=lambda i: {7: role, 9: event_role}.get(i), chunked=True,
               premium_subscribers=[NS(id=21), NS(id=99)])
    config = {"secret": SECRET, "announcements_channel_id": 5, "whitelist_channel_id": 6, "ping_role_id": 7,
              "event_role_id": 9}
    store = NS(data={"smp_config": {"1": config}}, save=AsyncMock())
    cog = smp.SMPCog(NS(store=store, get_guild=lambda i: guild if i == 1 else None))
    cog.lookup = AsyncMock(return_value=dict(PROFILE))
    return cog, guild, channel, partial, role


def message(guild, user: int, text: str):
    return NS(guild=guild, author=NS(bot=False, id=user), channel=NS(id=6), content=text, id=user * 10,
              add_reaction=AsyncMock(), reply=AsyncMock(), delete=AsyncMock())


async def serve(cog, port: int):
    app = web.Application()
    cog.register_web_routes(app)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    return runner, runner.addresses[0][1]


async def check_link() -> None:
    cog, guild, channel, partial, role = make_cog()
    config = cog.smp_config(1)
    runner, port = await serve(cog, 0)
    async with aiohttp.ClientSession() as session:
        async def sync(secret=SECRET, stamp=None, tamper=False, events=(), results=()):
            stamp = stamp or str(int(time.time()))
            body = json.dumps({"nonce": "n", "status": {"whitelist": False},
                               "events": list(events), "results": list(results)})
            headers = {"X-SMP-Time": stamp, "X-SMP-Signature": smp.sign(secret, stamp, body)}
            async with session.post(f"http://127.0.0.1:{port}/smp/sync",
                                    data=body + (" " if tamper else ""), headers=headers) as r:
                text = await r.text()
                if r.status == 200:
                    assert r.headers["X-SMP-Signature"] == smp.sign(SECRET, "n", text)
                return r.status, json.loads(text)

        assert (await sync(secret="nope"))[0] == 401
        assert (await sync(tamper=True))[0] == 401
        assert (await sync(stamp=str(int(time.time()) - 900)))[0] == 401

        nether = {"key": "nether-1-open", "type": "dimension_open", "name": "Nether", "at": 1}
        for _ in range(2):  # a repeated event must be confirmed but posted once
            assert (await sync(events=[nether]))[1]["accepted"] == ["nether-1-open"]
        channel.send.assert_awaited_once()
        sent = channel.send.await_args.kwargs
        assert sent["content"] == role.mention and sent["allowed_mentions"].roles == [role]
        assert "Nether is open" in sent["embed"].title

        bad = message(guild, 20, "hello there everyone")
        await cog.on_message(bad)
        bad.reply.assert_awaited_once()
        first = message(guild, 21, "notch")
        await cog.on_message(first)
        first.add_reaction.assert_awaited_once_with(smp.WAITING)
        thief = message(guild, 22, "Notch")
        await cog.on_message(thief)
        thief.reply.assert_awaited_once()
        assert list(config["whitelist"]) == ["21"]

        work = (await sync())[1]["whitelist"]
        assert [(w["action"], w["name"], w["uuid"]) for w in work] == [("add", "Notch", PROFILE["uuid"])]
        assert (await sync(results=[{"id": work[0]["id"], "ok": True}]))[1]["whitelist"] == []
        partial.add_reaction.assert_awaited_with(smp.ADDED)
        assert config["whitelist"]["21"]["state"] == "added"
        assert (await sync())[1]["boosters"] == [PROFILE["uuid"]]
        guild.premium_subscribers = [NS(id=99)]  # boosting without a linked account
        assert (await sync())[1]["boosters"] == []
        guild.chunked = False
        assert "boosters" not in (await sync())[1]

        soon = {"key": "event-soon-1", "type": "event_soon", "at": 1}
        assert (await sync(events=[soon]))[1]["accepted"] == ["event-soon-1"]
        assert channel.send.await_args.kwargs["content"] == "<@&9>"

        cog.lookup.return_value = {"name": "jeb_", "uuid": "853c80ef3c3749fdaa49938b674adae6"}
        await cog.on_message(message(guild, 21, "jeb_"))
        work = (await sync())[1]["whitelist"]
        assert sorted((w["action"], w["name"]) for w in work) == [("add", "jeb_"), ("remove", "Notch")]
        assert (await sync(results=[{"id": w["id"], "ok": True} for w in work]))[1]["whitelist"] == []
    await runner.cleanup()


async def check_chat() -> None:
    cog, guild, _, _, _ = make_cog()
    config = cog.smp_config(1)
    config["chat_channel_id"] = 8
    channel = MagicMock(spec=discord.TextChannel)
    channel.id, channel.send = 8, AsyncMock()
    hook = NS(send=AsyncMock(), user="bot", token="x")
    channel.webhooks, channel.create_webhook = AsyncMock(return_value=[]), AsyncMock(return_value=hook)
    channel.permissions_for.return_value = NS(manage_webhooks=True)
    guild.get_channel = lambda i: channel if i == 8 else None
    cog.bot.user = "bot"
    runner, port = await serve(cog, 0)
    task = asyncio.create_task(cog.post_game_chat())
    steve = "069a79f4-44e9-4726-a5be-fca90e38aaf5"

    def said(i, text, name="Notch"):
        return {"id": i, "kind": "chat", "name": name, "uuid": steve, "text": text}

    def discord_says(i, text):
        author = NS(bot=False, id=1, display_name="Cool\nName")
        return NS(guild=guild, author=author, channel=NS(id=8), content=text, clean_content=text, id=i, attachments=[], stickers=[])

    async with aiohttp.ClientSession() as session:
        async def sync(**extra):
            stamp = str(int(time.time()))
            body = json.dumps({"nonce": "n", "status": {"whitelist": True, "players": ["Notch"]}, "events": [], "results": [], **extra})
            async with session.post(f"http://127.0.0.1:{port}/smp/sync", data=body,
                                    headers={"X-SMP-Time": stamp, "X-SMP-Signature": smp.sign(SECRET, stamp, body)}) as r:
                assert r.status == 200
                return await r.json()

        assert "chat" not in await sync()  # plugin 1.0.0
        await cog.on_message(discord_says(1, "too early"))
        lines = [said("a", "hi @everyone"), said("b", "join 95.1.2.3:19093 or x.serverprism.online"),
                 {"id": "c", "kind": "join", "name": "Notch"}, said("d", "x", name="bad name!"),
                 {"id": "e", "kind": "death", "name": "Notch", "text": "Notch fell"}]
        assert (await sync(chat=lines))["chat"] == []
        await sync(chat=lines)  # a repeated call must not post twice
        await asyncio.sleep(0.6)
        hook.send.assert_awaited_once()
        assert hook.send.await_args.args[0] == "hi @everyone\njoin [hidden] or [hidden]"
        assert hook.send.await_args.kwargs["username"] == "Notch"
        assert hook.send.await_args.kwargs["allowed_mentions"].everyone is False
        channel.send.assert_awaited_once()
        assert channel.send.await_args.args[0] == "🟢 **Notch** joined the server\n💀 Notch fell"

        for i, text in ((2, "hello\nserver 1.2.3.4"), (3, "?online"), (4, "deleted by automod")):
            await cog.on_message(discord_says(i, text))
        await cog.on_raw_message_delete(NS(guild_id=1, message_id=4))
        assert (await sync(chat=[]))["chat"] == [{"name": "Cool Name", "text": "hello server [hidden]"}]
        assert (await sync(chat=[]))["chat"] == []
        config["ip"] = "play.example.com"
        assert smp.hide_address("1.2.3.4", config) == "1.2.3.4"
    task.cancel()
    await runner.cleanup()


async def check_stats() -> None:
    cog, guild, _, _, _ = make_cog()
    config = cog.smp_config(1)
    board_channel = MagicMock(spec=discord.TextChannel)
    board_channel.id, board_channel.name = 9, "『🏆』-smp-leaderboard"
    board_channel.send = AsyncMock(return_value=NS(id=99))
    edit = AsyncMock()
    board_channel.get_partial_message.return_value = NS(edit=edit)
    category = MagicMock(spec=discord.CategoryChannel)
    category.text_channels, category.overwrites = [], {}
    config["category_id"] = 4
    guild.get_channel = {4: category, 9: board_channel}.get
    guild.default_role = object()
    guild.create_text_channel = AsyncMock(return_value=board_channel)
    cog.bot.default_status = "idle"
    assert cog.status_text() == "idle"
    runner, port = await serve(cog, 0)
    async with aiohttp.ClientSession() as session:
        async def sync(**extra):
            stamp = str(int(time.time()))
            body = json.dumps({"nonce": "n", "status": {"whitelist": True, "players": ["Notch"]}, "events": [], "results": [], **extra})
            async with session.post(f"http://127.0.0.1:{port}/smp/sync", data=body,
                                    headers={"X-SMP-Time": stamp, "X-SMP-Signature": smp.sign(SECRET, stamp, body)}) as r:
                assert r.status == 200
                return await r.json()

        await sync()
        assert cog.status_text() == "1 player on the SMP" and not cog.last_sync[1]["stats"]
        board = {"kills": [{"name": "Not_ch", "value": "1,204"}], "playtime": [], "wanted": [], "hunters": []}
        for _ in range(2):
            await sync(board=board)
            await asyncio.sleep(0.05)
        guild.create_text_channel.assert_awaited_once()
        board_channel.send.assert_awaited_once()  # posted once, edited after that
        edit.assert_awaited_once()
        fields = board_channel.send.await_args.kwargs["embed"].fields
        assert fields[0].value == "🥇 **Not\\_ch** · 1,204" and fields[1].value == "Nobody yet"

        def ctx():
            typing = MagicMock()
            typing.__aenter__, typing.__aexit__ = AsyncMock(), AsyncMock(return_value=False)
            return NS(guild=guild, author=NS(id=21), reply=AsyncMock(), typing=lambda: typing)

        unlinked = ctx()
        await cog.stats.callback(cog, unlinked, who="")
        assert "don't know your Minecraft account" in unlinked.reply.await_args.args[0]
        config["whitelist"] = {"21": {**PROFILE, "state": "added"}}
        await sync(stats=[])
        asked = ctx()
        task = asyncio.create_task(cog.stats.callback(cog, asked, who=""))
        await asyncio.sleep(0.05)
        assert (await sync(stats=[]))["stats"] == [PROFILE["uuid"]]
        assert "stats" not in await sync(stats=[])
        dashed = "069a79f4-44e9-4726-a5be-fca90e38aaf5"
        await sync(stats=[{"uuid": dashed, "values": [{"name": "Kills", "value": "7"}]}])
        await asyncio.wait_for(task, 2)
        embed = asked.reply.await_args.kwargs["embed"]
        assert (embed.fields[0].name, embed.fields[0].value) == ("Kills", "7")
        assert not cog.stats_waiting
    line = smp.chat_line({"kind": "bounty", "name": "Notch", "text": "There is a bounty"}, config)
    assert line == ("Notch", None, "🎯 **There is a bounty**")
    await runner.cleanup()


async def check_event_role() -> None:
    cog, guild, channel, partial, role = make_cog()
    config = cog.smp_config(1)
    guild.roles, guild.create_role, partial.edit = [], AsyncMock(return_value=NS(id=9)), AsyncMock()
    guild.get_channel(5)
    config.pop("event_role_id")
    config["announcements_intro_id"] = 50
    for _ in range(2):
        await cog.ensure_event_role(guild)
    guild.create_role.assert_awaited_once()
    partial.edit.assert_awaited_once()
    assert config["event_role_id"] == 9
    config["event_role_id"] = 404  # deleted on purpose: only ?smpsetup brings it back
    await cog.ensure_event_role(guild)
    guild.create_role.assert_awaited_once()
    async with cog.setup_lock:
        await cog.ensure_event_role(guild)
    assert guild.create_role.await_count == 2

    member = MagicMock(spec=discord.Member)
    member.roles, member.add_roles, member.remove_roles = [], AsyncMock(), AsyncMock()
    press = NS(guild=guild, user=member, response=NS(send_message=AsyncMock()))
    config["event_role_id"] = 9
    await smp.PingRoleView(cog).toggle_events.callback(press)
    assert member.add_roles.await_args.args[0].mention == "<@&9>"
    member.roles = [role]
    await smp.PingRoleView(cog).toggle.callback(press)
    assert member.remove_roles.await_args.args[0] is role


async def check_calendar() -> None:
    cog, guild, _, _, _ = make_cog()
    config = cog.smp_config(1)
    channel = MagicMock(spec=discord.TextChannel)
    channel.id, channel.name, channel.send = 8, "x", AsyncMock(return_value=NS(id=80))
    edit = AsyncMock()
    channel.get_partial_message.return_value = NS(edit=edit)
    config["calendar_channel_id"] = 8
    guild.get_channel = {8: channel}.get
    cog.update_info = AsyncMock()
    runner, port = await serve(cog, 0)

    def shown():
        embed = (edit.await_args or channel.send.await_args).kwargs["embed"]
        return embed.description + "\n" + "\n".join(f.name + "\n" + f.value for f in embed.fields)

    async with aiohttp.ClientSession() as session:
        async def sync(**calendar):
            stamp = str(int(time.time()))
            body = json.dumps({"nonce": "n", "status": {}, "events": [], "results": [], "calendar": calendar})
            async with session.post(f"http://127.0.0.1:{port}/smp/sync", data=body,
                                    headers={"X-SMP-Time": stamp, "X-SMP-Signature": smp.sign(SECRET, stamp, body)}) as r:
                assert r.status == 200
            await asyncio.sleep(0.05)

        day, base = 86400000, {"nether_after": 172800000, "end_after": 518400000, "zone": "Europe/Amsterdam",
                               "boss_time": "21:00", "event_every": 180, "event_players": 3}
        waiting = {**base, "started_at": 0}
        await sync(**waiting)
        assert "coming soon" in shown() and "48 hours after" in shown() and "144 hours after" in shown()
        await sync(**waiting)
        channel.send.assert_awaited_once()
        assert not edit.await_count  # nothing changed

        ctx = NS(guild=guild, reply=AsyncMock())
        for bad in ("", "friday", "2020-01-01 17:00"):
            await cog.smpdate.callback(cog, ctx, when=bad)
            assert "start_planned" not in config
        await cog.smpdate.callback(cog, ctx, when="2099-01-09 17:00")
        planned = config["start_planned"]
        assert planned == 4071657600000  # 17:00 in Amsterdam is 16:00 UTC
        assert f"<t:{planned // 1000}:F>" in shown() and f"<t:{(planned + 2 * day) // 1000}:F>" in shown()
        assert f"<t:{planned // 1000}:F>" in smp.start_text(config)

        began = 1_800_000_000_000
        running = {**base, "started_at": began, "nether_open": True, "event_at": began + 5000, "week_at": began + 9000,
                   "bosses": [{"name": "Ancient_Golem", "at": began + 7000}]}
        await sync(**running)
        text = shown()
        assert "Open now" in text and "Ancient\\_Golem" in text and f"<t:{(began + 6 * day) // 1000}:F>" in text
        assert "started" in smp.start_text(config) and str(planned // 1000) not in text
        await sync(**{**running, "event_at": 0})
        assert "as soon as 3 players" in shown()
        await sync(**waiting)  # /smpnotstart: back to the planned date
        assert f"<t:{planned // 1000}:F>" in shown() and "Golem" not in shown()
        await cog.smpdate.callback(cog, ctx, when="off")
        assert "coming soon" in shown()
        channel.send.assert_awaited_once()
    assert len(smp.calendar_embed({}).fields) == 4
    await runner.cleanup()


async def check_smplink() -> None:
    cog, guild, _, _, _ = make_cog()
    ctx = NS(guild=guild, author=NS(send=AsyncMock()), reply=AsyncMock())
    await cog.smplink.callback(cog, ctx)
    text, code = ctx.author.send.await_args.args[0], cog.smp_config(1)["secret"]
    assert f'secret: "{code}"' in text and "config.yml" in text
    assert "smpdiscord link" not in text  # commands are posted publicly
    assert code not in ctx.reply.await_args.args[0]


async def check_info() -> None:
    cog, guild, _, _, _ = make_cog()
    config = cog.smp_config(1)
    for message in smp.info_messages(config):
        assert 1 <= len(message) <= 10 and sum(len(e) for e in message) <= 6000
        assert all(e.title and len(e.title) <= 256 and 0 < len(e.description) <= 4096 for e in message)
        text = " ".join(e.description for e in message)
        assert "{" not in text and not smp.SERVER_ADDRESS.search(text)
    channel = MagicMock(spec=discord.TextChannel)
    channel.id, channel.name = 8, "『📖』-smp-info"
    category = MagicMock(spec=discord.CategoryChannel)
    category.text_channels, category.overwrites = [], {}
    config["category_id"] = 4
    guild.name, guild.default_role = "Discord Club", object()
    guild.me = MagicMock()
    guild.me.display_avatar.url = "https://x/a.png"
    guild.get_channel = {4: category, 8: channel}.get
    guild.create_text_channel = AsyncMock(return_value=channel)
    ids = iter(range(100, 200))
    hook = NS(send=AsyncMock(side_effect=lambda **_: NS(id=next(ids))), edit_message=AsyncMock(), delete_message=AsyncMock())
    cog.webhooks[8] = hook
    count = len(smp.info_messages(config))
    await cog.update_info(guild)
    guild.create_text_channel.assert_awaited_once()
    assert guild.create_text_channel.await_args.kwargs["overwrites"][guild.default_role].send_messages is False
    assert hook.send.await_count == count and len(config["info_message_ids"]) == count
    assert "discord" not in hook.send.await_args.kwargs["username"].lower()  # Discord refuses that name
    await cog.update_info(guild)  # nothing changed: a restart posts and edits nothing
    assert hook.send.await_count == count and not hook.edit_message.await_count
    config["info_version"] = "older"
    await cog.update_info(guild)
    assert hook.send.await_count == count and hook.edit_message.await_count == count
    config["info_version"] = "older"
    hook.edit_message.side_effect = discord.NotFound(NS(status=404, reason=""), "gone")
    await cog.update_info(guild)
    assert hook.send.await_count == 2 * count and hook.delete_message.await_count == count
    guild.get_channel = {4: category}.get
    config["info_version"] = "older"
    await cog.update_info(guild)  # a deleted channel stays deleted
    guild.create_text_channel.assert_awaited_once()


async def main() -> None:
    check_tier_selection()
    for kind in ("start", "dimension_soon", "dimension_open", "boss_soon", "boss_open", "event", "event_soon"):
        assert smp.announcement_text({"type": kind, "name": "X", "at": 1})
    assert smp.announcement_text({"type": "other"}) is None
    await check_link()
    await check_chat()
    await check_stats()
    await check_event_role()
    await check_calendar()
    await check_smplink()
    await check_info()
    print("SMP checks passed.")


async def ask_stats(cog, seconds: int):
    """Stats of the test player, asked for near the end. Offline-mode UUIDs follow from the name."""
    import hashlib, uuid
    raw = bytearray(hashlib.md5(b"OfflinePlayer:Tester_1").digest())
    raw[6], raw[8] = raw[6] & 0x0F | 0x30, raw[8] & 0x3F | 0x80
    await asyncio.sleep(seconds - 8)
    return await asyncio.wait_for(cog.fetch_stats(1, uuid.UUID(bytes=bytes(raw)).hex), 7)


async def serve_for_plugin(port: int, seconds: int) -> None:
    """Lets the Minecraft plugin be tested against this code: check_smp.py --serve PORT SECONDS"""
    cog, guild, channel, _, _ = make_cog()
    await cog.on_message(message(guild, 21, "Notch"))
    cog.smp_config(1)["chat_channel_id"] = 8
    cog.post_line = AsyncMock()
    cog.to_game[1] = deque([{"id": 1, "name": "Tester", "text": text, "time": time.time() + seconds}
                            for text in ("hello from discord", "§cno colours <red>or tags", *sys.argv[4:])])
    cog.update_leaderboard = AsyncMock()
    task = asyncio.create_task(cog.post_game_chat())
    runner, _ = await serve(cog, port)
    asked = asyncio.create_task(ask_stats(cog, seconds))
    await asyncio.sleep(seconds)
    task.cancel()
    print(json.dumps({"titles": [c.kwargs["embed"].title for c in channel.send.await_args_list],
                      "chat": [c.args[1:] for c in cog.post_line.await_args_list],
                      "board": cog.boards.get(1), "stats": asked.result() if asked.done() and not asked.exception() else None,
                      "players": cog.last_sync.get(1, {}).get("players"),
                      "whitelist": cog.smp_config(1)["whitelist"]["21"]["state"]}, ensure_ascii=False))
    await runner.cleanup()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--serve"]:
        asyncio.run(serve_for_plugin(int(sys.argv[2]), int(sys.argv[3])))
    else:
        asyncio.run(main())
