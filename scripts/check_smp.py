"""Checks for the SMP channels: tier cleanup selection, plugin link, announcements and whitelist."""
from __future__ import annotations

import asyncio
import json
import sys
import time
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
    ]
    names = ("HT1", "LT5", "Sword Tester", "Matchmaking Ping", "Admin", "HT6", "Tester")
    roles = [NS(name=n, managed=False) for n in names]
    guild = NS(categories=[tiers, tests, logs, other], channels=[tiers, tests, logs, other, *items], roles=roles)
    channels, categories, found, kept = smp.find_tier_items(
        guild, {"matchmaking_channel_id": 16, "trivia_channel_id": 11})
    assert {c.id for c in channels} == {10, 13, 14, 16}, channels
    assert {c.id for c in categories} == {1, 2, 3}
    assert {r.name for r in found} == {"HT1", "LT5", "Sword Tester", "Matchmaking Ping"}
    assert {c.id for c in kept} == {11, 12, 17}


def make_cog():
    channel = MagicMock(spec=discord.TextChannel)
    channel.send = AsyncMock()
    partial = NS(add_reaction=AsyncMock(), remove_reaction=AsyncMock())
    channel.get_partial_message.return_value = partial
    role = MagicMock(spec=discord.Role)
    role.mention = "<@&7>"
    guild = NS(id=1, me=object(), get_channel=lambda i: channel if i in (5, 6) else None,
               get_role=lambda i: role if i == 7 else None)
    config = {"secret": SECRET, "announcements_channel_id": 5, "whitelist_channel_id": 6, "ping_role_id": 7}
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

        cog.lookup.return_value = {"name": "jeb_", "uuid": "853c80ef3c3749fdaa49938b674adae6"}
        await cog.on_message(message(guild, 21, "jeb_"))
        work = (await sync())[1]["whitelist"]
        assert sorted((w["action"], w["name"]) for w in work) == [("add", "jeb_"), ("remove", "Notch")]
        assert (await sync(results=[{"id": w["id"], "ok": True} for w in work]))[1]["whitelist"] == []
    await runner.cleanup()


async def main() -> None:
    check_tier_selection()
    for kind in ("start", "dimension_soon", "dimension_open", "boss_soon", "boss_open", "event"):
        assert smp.announcement_text({"type": kind, "name": "X", "at": 1})
    assert smp.announcement_text({"type": "other"}) is None
    await check_link()
    print("SMP checks passed.")


async def serve_for_plugin(port: int, seconds: int) -> None:
    """Lets the Minecraft plugin be tested against this code: check_smp.py --serve PORT SECONDS"""
    cog, guild, channel, _, _ = make_cog()
    await cog.on_message(message(guild, 21, "Notch"))
    runner, _ = await serve(cog, port)
    await asyncio.sleep(seconds)
    print(json.dumps({"titles": [c.kwargs["embed"].title for c in channel.send.await_args_list],
                      "whitelist": cog.smp_config(1)["whitelist"]["21"]["state"]}, ensure_ascii=False))
    await runner.cleanup()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--serve"]:
        asyncio.run(serve_for_plugin(int(sys.argv[2]), int(sys.argv[3])))
    else:
        asyncio.run(main())
