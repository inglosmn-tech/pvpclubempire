"""Deterministic voice moderation and extension-registration checks."""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import discord
from discord.ext import commands
from extensions.voice_music import _is_slur, SEVERITY_SECONDS, VoiceMusicCog


async def check_registration():
    bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
    async def noop_save():
        return None
    bot.store = SimpleNamespace(pool=None, data={}, save=noop_save)
    try:
        await bot.load_extension("extensions.voice_music")
        for name in ("voice", "voice-mod", "music", "play"):
            assert bot.tree.get_command(name) is not None, f"Missing slash command: /{name}"
        voice = bot.tree.get_command("voice")
        assert voice is not None
        assert not {command.name for command in voice.commands}.intersection({"setup", "config"}), "Obsolete voice setup/config commands must stay removed"
        source = (Path(__file__).resolve().parents[1] / "extensions" / "voice_music.py").read_text(encoding="utf-8")
        assert "app_commands.checks.is_owner" not in source, "Use a supported owner-only application-command check"
    finally:
        await bot.close()


def main():
    positives = [
        "nigger", "NIGGA", "niggas", "n-i-g-g-e-r", "n i g g e r",
        "n1gg3r", "you said nigga", "N-word", "n word",
    ]
    negatives = [
        "Niger", "Nigerian", "snigger", "bigger", "moderation discussion",
        "night gaming", "nothing bigger",
    ]
    for sample in positives:
        assert _is_slur(sample), f"Expected detection: {sample!r}"
    for sample in negatives:
        assert not _is_slur(sample), f"Unexpected false positive: {sample!r}"
    assert set(SEVERITY_SECONDS) == {"slur"}, "Only slurs may trigger automatic timeouts"
    source = (Path(__file__).resolve().parents[1] / "extensions" / "voice_music.py").read_text(encoding="utf-8")
    assert "guild.afk_channel and channel.id == guild.afk_channel.id" in source
    assert "guild.afk_channel_id" not in source, "Invalid discord.py AFK channel attribute would stop auto-join"
    classifier = object.__new__(VoiceMusicCog)
    assert asyncio.run(classifier._classify("you said nigga"))[0] == "slur"
    assert asyncio.run(classifier._classify("I will hurt you"))[0] is None
    assert asyncio.run(classifier._classify("there is nudity on screen"))[0] is None
    asyncio.run(check_registration())
    print("Voice moderation and slash-command checks passed.")


if __name__ == "__main__":
    main()
