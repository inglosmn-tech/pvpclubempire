"""Deterministic voice moderation and extension-registration checks."""
import asyncio
import sys
import time
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import discord
from discord.ext import commands
from extensions.voice_music import (
    _is_slur, SEVERITY_SECONDS, VoiceMusicCog,
    PCM_RATE, PCM_CHANNELS, PCM_WIDTH, AUDIO_MIN_FLUSH_SECONDS,
)




async def check_short_utterance_flush():
    # A short utterance below the full-window threshold must still be sent
    # after the speaker stops transmitting audio packets.
    cog = object.__new__(VoiceMusicCog)
    key = (123, 456)
    minimum = int(PCM_RATE * PCM_CHANNELS * PCM_WIDTH * AUDIO_MIN_FLUSH_SECONDS)
    cog.audio_last_packet = {key: time.monotonic() - 2}
    cog.audio_buffers = defaultdict(bytearray, {key: bytearray(minimum)})
    cog.audio_flush_tasks = {}
    received = []

    async def capture(guild_id, user_id, pcm):
        received.append((guild_id, user_id, len(pcm)))

    cog.process_audio = capture
    await cog._flush_after_silence(key)
    await asyncio.sleep(0)
    assert received == [(123, 456, minimum)], f"Short utterance was not flushed: {received!r}"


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
    assert "bot_perms = channel.permissions_for(bot_member)" in source, "Auto-join must use the bot's effective channel permissions"
    assert "everyone_perms = channel.permissions_for(guild.default_role)" not in source, "Private temp VCs must not be excluded just because @everyone is denied"
    assert "Always follow the currently busiest eligible human voice channel" in source, "Auto-join must follow the busiest channel without an extra switch delay"
    classifier = object.__new__(VoiceMusicCog)
    assert asyncio.run(classifier._classify("you said nigga"))[0] == "slur"
    assert asyncio.run(classifier._classify("I will hurt you"))[0] is None
    assert asyncio.run(classifier._classify("there is nudity on screen"))[0] is None
    source = (Path(__file__).resolve().parents[1] / "extensions" / "voice_music.py").read_text(encoding="utf-8")
    assert "AUDIO_SILENCE_FLUSH_SECONDS" in source, "Short utterance flush must remain enabled"
    assert "async def voice_diagnostics" in source, "Owner voice diagnostics command is missing"
    assert \"GROQ_API_KEY = os.getenv(\\\"GROQ_API_KEY\\\")\" in source, "Groq must be the default speech provider"
    assert \"whisper-large-v3-turbo\" in source and \"api.groq.com/openai/v1/audio/transcriptions\" in source, "Groq Whisper transcription endpoint is missing"
    leveling_source = (Path(__file__).resolve().parents[1] / "extensions" / "leveling.py").read_text(encoding="utf-8")
    assert leveling_source.count("async def deadchat_watcher") == 1, "Duplicate deadchat watcher overrides the working implementation"
    assert "self._deadchat_schedule(" not in leveling_source, "Deadchat watcher calls an undefined schedule helper"
    tiers_source = (Path(__file__).resolve().parents[1] / "extensions" / "pvpclubtiers.py").read_text(encoding="utf-8")
    assert "current_embed != embed.to_dict()" in tiers_source, "Queue panel refresh should skip unchanged message edits"
    asyncio.run(check_short_utterance_flush())
    asyncio.run(check_registration())
    print("Voice moderation, short-utterance flush and slash-command checks passed.")


if __name__ == "__main__":
    main()
