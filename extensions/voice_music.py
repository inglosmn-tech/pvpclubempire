"""Voice safety and music tools for PVPClub Empire.

Voice moderation is always active when receive and transcription dependencies
are available. Audio is buffered briefly per speaker and discarded.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
import random
import re
import shutil
import tempfile
import time
import wave
from contextlib import contextmanager
from datetime import timedelta
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

try:
    from discord.ext import voice_recv
except ImportError:  # Keep the rest of the bot usable if optional voice support is unavailable.
    voice_recv = None

try:
    import voice_recv_dave
    voice_recv_dave.install()
except ImportError:
    voice_recv_dave = None
except Exception:
    voice_recv_dave = None
    logging.getLogger("pvpclub-empire.voice_music").exception("Could not install DAVE voice receive compatibility")

# discord-ext-voice-recv is experimental. A malformed/DAVE video packet must
# never be allowed to kill its PacketRouter thread and silently stop moderation.
if voice_recv is not None:
    try:
        from discord.ext.voice_recv.opus import PacketDecoder
        _original_process_packet = PacketDecoder._process_packet

        def _safe_process_packet(self, packet):
            try:
                return _original_process_packet(self, packet)
            except Exception:
                self._last_seq = getattr(packet, "sequence", self._last_seq)
                self._last_ts = getattr(packet, "timestamp", self._last_ts)
                if not self.sink.wants_opus():
                    try:
                        self._decoder = discord.opus.Decoder()
                    except Exception:
                        log.exception("Could not reset Opus decoder after a bad packet")
                log.warning("Skipped an invalid voice packet; keeping the receive loop alive", exc_info=True)
                return None

        PacketDecoder._process_packet = _safe_process_packet
    except Exception:
        log.exception("Could not install voice receive packet recovery")

try:
    import yt_dlp
except ImportError:
    yt_dlp = None

log = logging.getLogger("pvpclub-empire.voice_music")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
TRANSCRIPTION_PROVIDER = os.getenv("VOICE_TRANSCRIPTION_PROVIDER", "groq").strip().lower()
# Spotify credentials are read at use time, not import time. Render may update
# environment variables independently of Python module import/reload timing.
AUDIO_SECONDS = 3
AUDIO_OVERLAP_SECONDS = 0.5
AUDIO_SILENCE_FLUSH_SECONDS = 0.8
AUDIO_MIN_FLUSH_SECONDS = 0.35
PCM_RATE = 48000
PCM_CHANNELS = 2
PCM_WIDTH = 2
MAX_QUEUE = 100
MAX_PLAYLIST = 50
SLUR_PATTERNS = (
    re.compile(r"(?<![a-z0-9])n[i1!|]g{2}[e3a@][r]?s?(?![a-z0-9])", re.I),
    # Whisper may censor the spoken slur as "N-word"; treat that transcript as a hit too.
    re.compile(r"(?<![a-z0-9])n[\s-]*word(?![a-z0-9])", re.I),
)
SEVERITY_SECONDS = {"slur": 15 * 60}


@contextmanager
def _youtube_cookie_file():
    """Expose Render-provided Netscape cookies to yt-dlp via a short-lived file.

    Set YOUTUBE_COOKIES_BASE64 to the base64-encoded contents of a Netscape
    cookies.txt export. YOUTUBE_COOKIES is also accepted for raw text.
    The temporary file is removed immediately after each extraction.
    """
    encoded = os.getenv("YOUTUBE_COOKIES_BASE64", "").strip()
    raw = os.getenv("YOUTUBE_COOKIES", "").strip()
    if encoded:
        try:
            cookie_text = base64.b64decode(encoded, validate=True).decode("utf-8")
        except Exception as exc:
            raise RuntimeError("YOUTUBE_COOKIES_BASE64 is invalid; provide base64-encoded Netscape cookies.txt content.") from exc
    else:
        cookie_text = raw
    if not cookie_text:
        yield None
        return
    if "Netscape" not in cookie_text[:200] and not cookie_text.lstrip().startswith("# HTTP Cookie File"):
        raise RuntimeError("YouTube cookies must be exported in Netscape cookies.txt format.")
    path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".txt", prefix="pvpclub-youtube-", delete=False) as handle:
            handle.write(cookie_text)
            handle.flush()
            path = handle.name
        yield path
    finally:
        if path:
            try:
                os.unlink(path)
            except OSError:
                log.warning("Could not remove temporary YouTube cookies file")


def _settings(bot: commands.Bot, guild_id: int) -> dict[str, Any]:
    all_settings = bot.store.data.setdefault("voice_music_settings", {})
    cfg = all_settings.setdefault(str(guild_id), {
        "enabled": True, "auto_join": True, "moderation": True, "music": True,
        "log_channel_id": None, "alert_channel_id": None, "excluded_channels": [],
        "excluded_categories": [], "exempt_roles": [], "language": "en",
        "switch_after": 30, "idle_disconnect": 300, "retention_days": 7,
    })
    cfg["enabled"] = cfg["auto_join"] = cfg["moderation"] = True
    return cfg


async def _save(bot: commands.Bot) -> None:
    await bot.store.save()


def _is_staff(member: discord.Member) -> bool:
    p = member.guild_permissions
    return p.manage_guild or p.administrator or p.manage_messages


async def _is_bot_owner(interaction: discord.Interaction) -> bool:
    return await interaction.client.is_owner(interaction.user)


def _normalise(text: str) -> str:
    value = text.casefold()
    value = value.replace("0", "o").replace("1", "i").replace("3", "e").replace("@", "a")
    value = re.sub(r"[^a-z0-9]+", "", value)
    return value


def _is_slur(text: str) -> bool:
    # Match complete normalized words and split letter-by-letter forms.
    tokens = [re.sub(r"[^a-z0-9]", "", part.casefold()) for part in text.split()]
    tokens = [token for token in tokens if token]
    variants = {"nigger", "niggers", "nigga", "niggas"}
    for index, token in enumerate(tokens):
        if _normalise(token) in variants:
            return True
        for width in range(2, 7):
            pieces = tokens[index:index + width]
            if len(pieces) == width and all(len(piece) <= 2 for piece in pieces):
                if _normalise("".join(pieces)) in variants:
                    return True
    return any(pattern.search(text) for pattern in SLUR_PATTERNS)


class SpeakerSink(voice_recv.AudioSink if voice_recv else object):
    """Thread-safe handoff of decoded per-speaker PCM to the asyncio loop."""
    def __init__(self, cog: "VoiceMusicCog", guild_id: int, loop: asyncio.AbstractEventLoop):
        if voice_recv:
            super().__init__()
        self.cog = cog
        self.guild_id = guild_id
        self.loop = loop

    def wants_opus(self) -> bool:
        return False

    def write(self, user, data):
        if user is None or getattr(user, "bot", False) or not getattr(data, "pcm", None):
            return
        payload = bytes(data.pcm)
        self.loop.call_soon_threadsafe(self.cog.accept_pcm, self.guild_id, int(user.id), payload)

    def cleanup(self):
        return


@dataclass
class Track:
    title: str
    webpage_url: str
    stream_url: str
    duration: int | None
    requester_id: int
    thumbnail: str | None = None
    source: str = "YouTube"


class MusicState:
    def __init__(self):
        self.queue: deque[Track] = deque()
        self.current: Track | None = None
        self.loop_mode = "off"
        self.volume = 0.65
        self.text_channel_id: int | None = None
        self.started_at = 0.0
        self.lock = asyncio.Lock()
        self.idle_task: asyncio.Task | None = None


class VoiceMusicCog(commands.Cog):
    voice_group = app_commands.Group(name="voice", description="Voice moderation and automatic voice presence")
    mod_group = app_commands.Group(name="voice-mod", description="Voice moderation history and controls")
    music_group = app_commands.Group(name="music", description="Music playback controls")

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.audio_buffers: dict[tuple[int, int], bytearray] = defaultdict(bytearray)
        self.audio_last_sent: dict[tuple[int, int], float] = defaultdict(float)
        self.audio_locks: dict[tuple[int, int], asyncio.Lock] = {}
        self.audio_flush_tasks: dict[tuple[int, int], asyncio.Task] = {}
        self.audio_last_packet: dict[tuple[int, int], float] = {}
        self.api_health: dict[str, Any] = {"status": "not_checked", "last_error": None, "last_error_at": None, "last_success_at": None, "quota_exceeded": False}
        self.last_slur_action: dict[tuple[int, int], float] = {}
        self.stats: dict[int, dict[str, Any]] = defaultdict(lambda: {"segments": 0, "violations": 0, "timeouts": 0, "warnings": 0, "audio_packets": 0, "transcriptions": 0, "api_errors": 0, "last_transcription": None, "last_audio": None})
        self.music: dict[int, MusicState] = defaultdict(MusicState)
        self.switch_candidates: dict[int, tuple[int, float]] = {}
        self.spotify_token: tuple[str, float] | None = None
        self._voice_warning_sent = False

    @staticmethod
    def _spotify_credentials() -> tuple[str, str]:
        client_id = os.getenv("SPOTIFY_CLIENT_ID", "").strip()
        client_secret = os.getenv("SPOTIFY_CLIENT_SECRET", "").strip()
        return client_id, client_secret

    async def cog_load(self):
        client_id, client_secret = self._spotify_credentials()
        log.info(
            "Spotify configuration at startup: client_id=%s, client_secret=%s",
            "present" if client_id else "MISSING",
            "present" if client_secret else "MISSING",
        )
        pool = self._pool()
        if pool is not None:
            await pool.execute("""CREATE TABLE IF NOT EXISTS pvpclub_voice_incidents (
                id BIGSERIAL PRIMARY KEY, guild_id BIGINT NOT NULL, user_id BIGINT NOT NULL,
                category TEXT NOT NULL, confidence DOUBLE PRECISION NOT NULL DEFAULT 0,
                action TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )""")
            await pool.execute("""CREATE INDEX IF NOT EXISTS pvpclub_voice_incidents_user_idx
                ON pvpclub_voice_incidents(guild_id,user_id,created_at DESC)""")
        if not self.auto_voice.is_running():
            self.auto_voice.start()

    def cog_unload(self):
        self.auto_voice.cancel()
        for task in self.audio_flush_tasks.values():
            task.cancel()
        for state in self.music.values():
            if state.idle_task:
                state.idle_task.cancel()

    def _pool(self):
        return getattr(self.bot.store, "pool", None)

    async def _incident(self, guild_id: int, user_id: int, category: str, confidence: float, action: str):
        pool = self._pool()
        if pool:
            await pool.execute(
                "INSERT INTO pvpclub_voice_incidents(guild_id,user_id,category,confidence,action) VALUES($1,$2,$3,$4,$5)",
                guild_id, user_id, category, confidence, action,
            )

    async def _log(self, guild: discord.Guild, embed: discord.Embed, *, alert: bool = False):
        cfg = _settings(self.bot, guild.id)
        channel_id = cfg.get("alert_channel_id") if alert else cfg.get("log_channel_id")
        channel = guild.get_channel(int(channel_id)) if channel_id else None
        if channel is None and alert:
            channel_id = cfg.get("log_channel_id")
            channel = guild.get_channel(int(channel_id)) if channel_id else None
        if isinstance(channel, discord.TextChannel):
            try:
                await channel.send(embed=embed)
            except discord.HTTPException:
                log.warning("Could not send voice moderation log in guild %s", guild.id)

    async def _transcribe(self, pcm: bytes, language: str = "en") -> str | None:
        provider = "openai" if TRANSCRIPTION_PROVIDER == "openai" else "groq"
        if provider == "openai":
            api_key, endpoint, model = OPENAI_API_KEY, "https://api.openai.com/v1/audio/transcriptions", "whisper-1"
        else:
            api_key, endpoint, model = GROQ_API_KEY, "https://api.groq.com/openai/v1/audio/transcriptions", "whisper-large-v3-turbo"
        if not api_key:
            self.api_health.update({"status": "missing_key", "provider": provider, "last_error": f"{provider.upper()} API key is not configured"})
            raise RuntimeError(f"{provider.upper()} API key is not configured; set {'OPENAI_API_KEY' if provider == 'openai' else 'GROQ_API_KEY'} in Render")
        if not pcm or len(pcm) < int(PCM_RATE * PCM_CHANNELS * PCM_WIDTH * 0.1):
            log.debug("Skipped an audio segment shorter than 100 ms")
            return None
        wav = io.BytesIO()
        with wave.open(wav, "wb") as out:
            out.setnchannels(PCM_CHANNELS)
            out.setsampwidth(PCM_WIDTH)
            out.setframerate(PCM_RATE)
            out.writeframes(pcm)
        timeout = aiohttp.ClientTimeout(total=25, connect=8, sock_read=20)
        headers = {"Authorization": f"Bearer {api_key}"}
        last_error = None
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for attempt in range(3):
                form = aiohttp.FormData()
                form.add_field("file", wav.getvalue(), filename="voice.wav", content_type="audio/wav")
                form.add_field("model", model)
                form.add_field("language", language[:12] or "en")
                form.add_field("prompt", "Transcribe speech verbatim. Do not censor or omit profanity, slurs, or offensive words. Write the exact words spoken.")
                try:
                    async with session.post(endpoint, data=form, headers=headers) as response:
                        if response.status == 200:
                            data = await response.json()
                            transcript = str(data.get("text", "")).strip() or None
                            self.api_health.update({"status": "working", "provider": provider, "last_success_at": discord.utils.utcnow().isoformat(), "last_error": None, "quota_exceeded": False})
                            return transcript
                        try:
                            payload = await response.json()
                        except Exception:
                            payload = {}
                        error = payload.get("error", {}) if isinstance(payload, dict) else {}
                        error_type = str(error.get("type") or "unknown")
                        error_code = str(error.get("code") or "unknown")
                        message = str(error.get("message") or "")[:240]
                        quota = response.status == 429 and (error_code in {"insufficient_quota", "billing_hard_limit_reached"} or error_type == "insufficient_quota")
                        detail = f"HTTP {response.status} · {error_type}/{error_code}" + (f" · {message}" if message else "")
                        self.api_health.update({"status": "quota_exceeded" if quota else "error", "provider": provider, "last_error": detail, "last_error_at": discord.utils.utcnow().isoformat(), "quota_exceeded": quota})
                        retryable = (response.status >= 500) or (response.status == 429 and not quota and error_code in {"rate_limit_exceeded", "unknown"})
                        if retryable and attempt < 2:
                            retry_after = response.headers.get("Retry-After")
                            try:
                                delay = min(5.0, max(0.5, float(retry_after))) if retry_after else 1.0 * (attempt + 1)
                            except ValueError:
                                delay = 1.0 * (attempt + 1)
                            log.warning("%s voice transcription temporary API failure (%s); retrying in %.1fs", provider, detail, delay)
                            await asyncio.sleep(delay)
                            continue
                        log.error("%s voice transcription API failed: %s", provider, detail)
                        raise RuntimeError(f"{provider.title()} transcription failed: {detail}")
                except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    last_error = f"{type(exc).__name__}: {str(exc)[:180]}"
                    self.api_health.update({"status": "network_error", "provider": provider, "last_error": last_error, "last_error_at": discord.utils.utcnow().isoformat(), "quota_exceeded": False})
                    if attempt < 2:
                        await asyncio.sleep(0.75 * (attempt + 1))
                        continue
                    log.exception("%s voice transcription network request failed after retries", provider)
                    raise RuntimeError(last_error) from exc
        raise RuntimeError(last_error or f"{provider.title()} transcription failed without a response")

    async def _classify(self, text: str) -> tuple[str | None, float]:
        # Automatic timeouts are deliberately limited to configured N-word
        # variants. Other moderation categories are not punishable by this system.
        return ("slur", 0.99) if _is_slur(text) else (None, 0.0)

    def accept_pcm(self, guild_id: int, user_id: int, pcm: bytes):
        key = (guild_id, user_id)
        now = time.monotonic()
        self.audio_last_packet[key] = now
        self.stats[guild_id]["audio_packets"] += 1
        self.stats[guild_id]["last_audio"] = discord.utils.utcnow().isoformat()
        buffer = self.audio_buffers[key]
        buffer.extend(pcm)
        bytes_per_second = PCM_RATE * PCM_CHANNELS * PCM_WIDTH
        threshold = bytes_per_second * AUDIO_SECONDS
        # Emit full windows during continuous speech, retaining a small overlap.
        if len(buffer) > threshold * 3:
            del buffer[:-threshold]
        while len(buffer) >= threshold:
            chunk = bytes(buffer[:threshold])
            overlap = int(bytes_per_second * AUDIO_OVERLAP_SECONDS)
            del buffer[:max(1, threshold - overlap)]
            self.audio_last_sent[key] = now
            asyncio.create_task(self.process_audio(guild_id, user_id, chunk))
        # Flush short utterances after speech stops so a single word is not lost.
        task = self.audio_flush_tasks.get(key)
        if task is None or task.done():
            self.audio_flush_tasks[key] = asyncio.create_task(self._flush_after_silence(key))

    async def _flush_after_silence(self, key: tuple[int, int]):
        try:
            while True:
                await asyncio.sleep(AUDIO_SILENCE_FLUSH_SECONDS)
                if time.monotonic() - self.audio_last_packet.get(key, 0.0) < AUDIO_SILENCE_FLUSH_SECONDS:
                    continue
                buffer = self.audio_buffers.get(key)
                if buffer:
                    minimum = int(PCM_RATE * PCM_CHANNELS * PCM_WIDTH * AUDIO_MIN_FLUSH_SECONDS)
                    chunk = bytes(buffer)
                    buffer.clear()
                    if len(chunk) >= minimum:
                        asyncio.create_task(self.process_audio(key[0], key[1], chunk))
                return
        finally:
            self.audio_flush_tasks.pop(key, None)

    async def process_audio(self, guild_id: int, user_id: int, pcm: bytes):
        cfg = _settings(self.bot, guild_id)
        if not cfg.get("moderation"):
            return
        provider = "openai" if TRANSCRIPTION_PROVIDER == "openai" else "groq"
        api_key = OPENAI_API_KEY if provider == "openai" else GROQ_API_KEY
        if not api_key:
            required_key = "OPENAI_API_KEY" if provider == "openai" else "GROQ_API_KEY"
            self.api_health.update({"status": "missing_key", "provider": provider, "last_error": f"{required_key} is not configured"})
            log.error("Voice moderation cannot transcribe: %s is missing", required_key)
            return
        lock = self.audio_locks.setdefault((guild_id, user_id), asyncio.Lock())
        async with lock:
            guild = self.bot.get_guild(guild_id)
            member = guild.get_member(user_id) if guild else None
            if not guild or not member or member.bot:
                return
            if any(role.id in cfg.get("exempt_roles", []) for role in member.roles):
                return
            self.stats[guild_id]["segments"] += 1
            try:
                transcript = await self._transcribe(pcm, str(cfg.get("language", "en")))
            except Exception as exc:
                self.stats[guild_id]["api_errors"] += 1
                self.api_health.setdefault("last_error", str(exc))
                log.exception("Voice transcription failed for guild %s", guild_id)
                return
            if not transcript:
                log.info("Voice audio segment from user %s in guild %s produced no transcript", user_id, guild_id)
                return
            self.stats[guild_id]["transcriptions"] += 1
            self.stats[guild_id]["last_transcription"] = discord.utils.utcnow().isoformat()
            log.info("Voice transcription completed for user %s in guild %s (transcript omitted from logs)", user_id, guild_id)
            category, confidence = await self._classify(transcript)
            if category != "slur":
                return
            # Audio chunks overlap slightly to avoid losing words at boundaries;
            # suppress duplicate actions for the same overlapping utterance.
            action_key = (guild_id, user_id)
            now = time.monotonic()
            if now - self.last_slur_action.get(action_key, 0.0) < 8:
                return
            self.last_slur_action[action_key] = now
            duration = SEVERITY_SECONDS["slur"]
            pool = self._pool()
            previous = 0
            if pool:
                try:
                    previous = await pool.fetchval(
                        "SELECT COUNT(*) FROM pvpclub_voice_incidents WHERE guild_id=$1 AND user_id=$2 AND category=$3",
                        guild_id, user_id, category,
                    )
                except Exception:
                    # Database trouble must not silently disable the immediate safety action.
                    log.exception("Could not read voice escalation history; applying first-offence timeout")
            duration = (15 * 60, 60 * 60, 6 * 60 * 60, 24 * 60 * 60)[min(int(previous or 0), 3)]
            try:
                if member.id == guild.owner_id or member == guild.me or not guild.me.guild_permissions.moderate_members:
                    await self._incident(guild_id, user_id, category, confidence, "staff-review")
                    return
                if member.top_role >= guild.me.top_role:
                    await self._incident(guild_id, user_id, category, confidence, "hierarchy-blocked")
                    return
                await member.timeout(discord.utils.utcnow() + timedelta(seconds=duration), reason=f"Voice moderation: {category}")
                action = f"Timed out for {duration // 60} minutes"
                self.stats[guild_id]["timeouts"] += 1
                self.stats[guild_id]["violations"] += 1
                await self._incident(guild_id, user_id, category, confidence, action)
                embed = discord.Embed(title="🔊 Voice Security Enforcement", color=0xE74C3C)
                embed.add_field(name="Member", value=member.mention, inline=True)
                embed.add_field(name="Violation", value=category.replace("_", " ").title(), inline=True)
                embed.add_field(name="Confidence", value=f"{confidence:.0%}", inline=True)
                embed.add_field(name="Action", value=action, inline=False)
                embed.set_footer(text="Audio is not retained. Transcription evidence is not stored.")
                await self._log(guild, embed, alert=True)
                try:
                    await member.send(f"You were timed out in **{guild.name}** for a voice-chat moderation violation ({category}).")
                except discord.HTTPException:
                    pass
            except discord.Forbidden:
                log.warning("Missing permission to timeout voice offender %s in %s", user_id, guild_id)
                await self._incident(guild_id, user_id, category, confidence, "permission-denied")
            except discord.HTTPException:
                log.exception("Discord rejected voice timeout for %s in guild %s", user_id, guild_id)
                await self._incident(guild_id, user_id, category, confidence, "discord-api-error")
            except Exception:
                log.exception("Unexpected voice moderation failure for %s in guild %s", user_id, guild_id)
                await self._incident(guild_id, user_id, category, confidence, "internal-error")

    @tasks.loop(seconds=15)
    async def auto_voice(self):
        if voice_recv is None:
            return
        for guild in self.bot.guilds:
            cfg = _settings(self.bot, guild.id)
            if not cfg.get("enabled"):
                continue
            candidates = []
            for channel in guild.voice_channels:
                if channel.id in cfg.get("excluded_channels", []) or (channel.category_id in cfg.get("excluded_categories", [])):
                    continue
                bot_member = guild.me
                if bot_member is None:
                    continue
                bot_perms = channel.permissions_for(bot_member)
                if not bot_perms.view_channel or not bot_perms.connect:
                    continue
                if guild.afk_channel and channel.id == guild.afk_channel.id:
                    continue
                humans = [m for m in channel.members if not m.bot]
                if humans:
                    candidates.append((len(humans), channel))
            if not candidates:
                # Do not keep the bot sitting in an empty voice channel.
                current = guild.voice_client
                if current and current.is_connected():
                    state = self.music[guild.id]
                    state.queue.clear()
                    state.current = None
                    state.started_at = 0
                    if state.idle_task:
                        state.idle_task.cancel()
                        state.idle_task = None
                    try:
                        if current.is_playing() or current.is_paused():
                            current.stop()
                        await current.disconnect(force=True)
                        log.info("Left voice channel in guild %s because no eligible human members remain", guild.id)
                    except (discord.HTTPException, asyncio.TimeoutError):
                        log.exception("Could not leave empty voice channel in guild %s", guild.id)
                continue
            candidates.sort(key=lambda x: x[0], reverse=True)
            best = candidates[0][1]
            current = guild.voice_client
            if current and current.is_connected():
                if current.channel and current.channel.id == best.id:
                    try:
                        await guild.change_voice_state(channel=current.channel, self_deaf=False, self_mute=False)
                    except discord.HTTPException:
                        log.exception("Could not clear self-deafen state in guild %s", guild.id)
                    await self._ensure_listener(guild)
                    continue
                current_count = len([m for m in current.channel.members if not m.bot]) if current.channel else 0
                best_count = len([m for m in best.members if not m.bot])
                if best_count < current_count + 1:
                    continue
                try:
                    # Always follow the currently busiest eligible human voice channel.
                    # Moving preserves the active voice client and music playback.
                    await current.move_to(best)
                    await guild.change_voice_state(channel=best, self_deaf=False, self_mute=False)
                    self.switch_candidates.pop(guild.id, None)
                    await self._ensure_listener(guild)
                    continue
                except discord.HTTPException:
                    log.exception("Could not move voice bot to busier channel in guild %s", guild.id)
                    continue
            try:
                vc = await best.connect(cls=voice_recv.VoiceRecvClient, self_deaf=False, self_mute=False)
                await self._ensure_listener(guild)
                notice_channel = guild.system_channel
                if notice_channel:
                    try:
                        await notice_channel.send("🔊 **PVPClub voice moderation is active** in " + best.mention + ". Short audio segments are transcribed for moderation; raw audio is not saved.")
                    except discord.HTTPException:
                        pass
            except Exception:
                log.exception("Automatic voice join failed in guild %s", guild.id)

    @auto_voice.before_loop
    async def before_auto_voice(self):
        await self.bot.wait_until_ready()

    async def _join(self, channel: discord.VoiceChannel, *, listen: bool):
        if voice_recv is None:
            raise RuntimeError("Voice receive support is not installed.")
        guild = channel.guild
        vc = guild.voice_client
        if vc and vc.is_connected():
            if vc.channel.id != channel.id:
                await vc.move_to(channel)
        else:
            try:
                vc = await channel.connect(cls=voice_recv.VoiceRecvClient, self_deaf=False, self_mute=False)
            except discord.ClientException as exc:
                # auto_voice and /play can attempt to connect in the same interval.
                # Reuse the connection if the other task won the race.
                existing = guild.voice_client
                if existing and existing.is_connected():
                    vc = existing
                    if vc.channel.id != channel.id:
                        await vc.move_to(channel)
                else:
                    raise exc
        await guild.change_voice_state(channel=channel, self_deaf=False, self_mute=False)
        await self._ensure_listener(guild)
        return vc

    def _voice_receive_after(self, guild_id: int):
        def after(error):
            if error is None:
                return
            log.error("Voice receive stopped in guild %s; retrying: %s", guild_id, error)
            loop = self.bot.loop
            if not loop.is_closed():
                loop.call_soon_threadsafe(lambda: asyncio.create_task(self._restart_listener(guild_id)))
        return after

    async def _restart_listener(self, guild_id: int):
        await asyncio.sleep(2)
        guild = self.bot.get_guild(guild_id)
        if guild and guild.voice_client and guild.voice_client.is_connected():
            await self._ensure_listener(guild)

    async def _ensure_listener(self, guild: discord.Guild):
        cfg = _settings(self.bot, guild.id)
        vc = guild.voice_client
        if not (voice_recv and cfg.get("moderation") and vc and vc.is_connected()):
            return
        if not (GROQ_API_KEY if TRANSCRIPTION_PROVIDER != "openai" else OPENAI_API_KEY):
            required_key = "GROQ_API_KEY" if TRANSCRIPTION_PROVIDER != "openai" else "OPENAI_API_KEY"
            self.api_health.update({"status": "missing_key", "last_error": f"{required_key} is not configured"})
            log.error("Voice receive is connected but transcription is disabled: %s is missing", required_key)
            return
        if vc.is_listening():
            return
        # Start the receive reader even while DAVE is negotiating. The DAVE
        # compatibility layer handles frames once the session becomes ready;
        # refusing to listen here can leave the bot permanently deaf.
        session = getattr(getattr(vc, "_connection", None), "dave_session", None)
        if session is not None and not getattr(session, "ready", False):
            log.info("Starting voice reader while DAVE negotiates in guild %s", guild.id)
        try:
            vc.listen(SpeakerSink(self, guild.id, self.bot.loop), after=self._voice_receive_after(guild.id))
            log.info("Voice moderation listener started in guild %s / channel %s", guild.id, vc.channel.id if vc.channel else "unknown")
        except Exception:
            log.exception("Could not start voice listener in guild %s", guild.id)

    async def _resolve_track(self, query: str, requester_id: int) -> list[Track]:
        if yt_dlp is None:
            raise RuntimeError("yt-dlp is not installed.")
        def extract():
            with _youtube_cookie_file() as cookie_file:
                options = {"format": "bestaudio/best", "quiet": True, "no_warnings": True, "extract_flat": "in_playlist", "playlistend": MAX_PLAYLIST, "default_search": "ytsearch1", "noplaylist": False}
                if cookie_file:
                    options["cookiefile"] = cookie_file
                with yt_dlp.YoutubeDL(options) as ydl:
                    return ydl.extract_info(query, download=False)
        try:
            info = await asyncio.to_thread(extract)
        except Exception as exc:
            message = str(exc)
            if "Sign in to confirm" in message or "not a bot" in message.lower():
                if not (os.getenv("YOUTUBE_COOKIES_BASE64") or os.getenv("YOUTUBE_COOKIES")):
                    raise RuntimeError("YouTube blocked this server. Add YOUTUBE_COOKIES_BASE64 in Render using a Netscape-format cookies.txt export (base64-encoded), then redeploy. Never paste cookies into Discord or GitHub.") from exc
                raise RuntimeError("YouTube still rejected the configured cookies. Export a fresh Netscape cookies.txt file and update YOUTUBE_COOKIES_BASE64 in Render.") from exc
            raise
        entries = info.get("entries") if isinstance(info, dict) else None
        if entries is not None:
            tracks = []
            for item in entries:
                if not item:
                    continue
                url = item.get("url") or item.get("webpage_url")
                webpage = item.get("webpage_url") or (f"https://www.youtube.com/watch?v={item.get('id')}" if item.get("id") else None)
                if not webpage:
                    continue
                tracks.append(Track(str(item.get("title") or "Unknown title"), webpage, str(url or webpage), int(item["duration"]) if item.get("duration") else None, requester_id, item.get("thumbnail")))
            return tracks[:MAX_PLAYLIST]
        if not info:
            return []
        webpage = info.get("webpage_url") or query
        # Resolve the playable stream URL at playback time to avoid expired URLs.
        return [Track(str(info.get("title") or "Unknown title"), webpage, webpage, int(info["duration"]) if info.get("duration") else None, requester_id, info.get("thumbnail"))]

    async def _refresh_stream(self, track: Track) -> str:
        def extract():
            with _youtube_cookie_file() as cookie_file:
                options = {"format": "bestaudio/best", "quiet": True, "no_warnings": True, "noplaylist": True}
                if cookie_file:
                    options["cookiefile"] = cookie_file
                with yt_dlp.YoutubeDL(options) as ydl:
                    return ydl.extract_info(track.webpage_url, download=False)
        try:
            info = await asyncio.to_thread(extract)
        except Exception as exc:
            message = str(exc)
            if "Sign in to confirm" in message or "not a bot" in message.lower():
                raise RuntimeError("YouTube rejected the request during playback. Refresh the Netscape cookies.txt export and update YOUTUBE_COOKIES_BASE64 in Render.") from exc
            raise
        return str(info.get("url") or track.webpage_url)

    async def _start_next(self, guild: discord.Guild):
        state = self.music[guild.id]
        async with state.lock:
            if state.current and state.loop_mode == "track":
                track = state.current
            elif state.queue:
                if state.current and state.loop_mode == "queue":
                    state.queue.append(state.current)
                track = state.queue.popleft()
            else:
                state.current = None
                state.started_at = 0
                return
            state.current = track
        vc = guild.voice_client
        if not vc or not vc.is_connected():
            return
        try:
            stream = await self._refresh_stream(track)
            source = discord.PCMVolumeTransformer(
                discord.FFmpegPCMAudio(stream, before_options="-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5", options="-vn"),
                volume=state.volume,
            )
            state.started_at = time.monotonic()
            def after(error):
                if error:
                    log.warning("Music playback ended with an error: %s", error)
                self.bot.loop.call_soon_threadsafe(lambda: asyncio.create_task(self._start_next(guild)))
            vc.play(source, after=after)
        except Exception:
            log.exception("Could not start music track in guild %s", guild.id)
            await self._start_next(guild)

    async def _spotify_tracks(self, url: str, requester_id: int) -> list[Track]:
        client_id, client_secret = self._spotify_credentials()
        if not client_id or not client_secret:
            missing = []
            if not client_id:
                missing.append("SPOTIFY_CLIENT_ID")
            if not client_secret:
                missing.append("SPOTIFY_CLIENT_SECRET")
            raise RuntimeError(
                f"Spotify credentials are missing from this running bot: {', '.join(missing)}. "
                "Add them to the PVPClub Empire Render service and restart the service."
            )

        parsed = urlparse(url)
        parts = parsed.path.strip("/").split("/")
        if len(parts) < 2 or parts[0] not in {"playlist", "album", "track"}:
            raise RuntimeError("Unsupported Spotify link. Use a Spotify playlist, album, or track URL.")
        kind, item_id = parts[0], parts[1]
        now = time.monotonic()
        if not self.spotify_token or self.spotify_token[1] < now + 30:
            credentials = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
            timeout = aiohttp.ClientTimeout(total=15, connect=5)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    "https://accounts.spotify.com/api/token",
                    data={"grant_type": "client_credentials"},
                    headers={"Authorization": f"Basic {credentials}"},
                ) as resp:
                    if resp.status != 200:
                        try:
                            error_data = await resp.json()
                        except Exception:
                            error_data = {}
                        error = str(error_data.get("error_description") or error_data.get("error") or "unknown error")[:240]
                        if resp.status in {400, 401}:
                            raise RuntimeError(
                                f"Spotify rejected the Client ID/Client Secret (HTTP {resp.status}: {error}). "
                                "Check that both values belong to the same Spotify Developer app and replace any old secret."
                            )
                        raise RuntimeError(f"Spotify token request failed (HTTP {resp.status}: {error}).")
                    token_data = await resp.json()
            self.spotify_token = (token_data["access_token"], now + int(token_data.get("expires_in", 3600)))
            log.info("Spotify authentication successful; access token cached (secret values omitted).")

        token = self.spotify_token[0]
        endpoint = "playlists" if kind == "playlist" else "albums" if kind == "album" else "tracks"
        api_url = f"https://api.spotify.com/v1/{endpoint}/{item_id}" + ("/items" if kind == "playlist" else "")
        timeout = aiohttp.ClientTimeout(total=20, connect=5)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(api_url, headers={"Authorization": f"Bearer {token}"}) as resp:
                if resp.status != 200:
                    try:
                        error_data = await resp.json()
                    except Exception:
                        error_data = {}
                    error_obj = error_data.get("error", {}) if isinstance(error_data, dict) else {}
                    # Spotify error formats vary; retain the useful response body
                    # in the user-facing diagnostic, but never include credentials.
                    message = str(
                        error_obj.get("message")
                        or error_obj.get("reason")
                        or error_data.get("message")
                        or error_data.get("error_description")
                        or error_data
                        or "unknown error"
                    )[:400]
                    log.warning("Spotify metadata API returned HTTP %s: %s", resp.status, message)
                    if resp.status == 401:
                        self.spotify_token = None
                        raise RuntimeError("Spotify access token was rejected. Please try /play again.")
                    if resp.status == 403:
                        raise RuntimeError(
                            f"Spotify denied access to this playlist (HTTP 403: {message}). "
                            "Check playlist availability and your Spotify app's Web API access."
                        )
                    if resp.status == 404:
                        raise RuntimeError("Spotify playlist/album/track not found, or it is not publicly accessible.")
                    raise RuntimeError(f"Spotify metadata lookup failed (HTTP {resp.status}: {message}).")
                data = await resp.json()

        items = data.get("items", []) if kind == "playlist" else data.get("tracks", {}).get("items", []) if kind == "album" else [{"track": data}]
        results = []
        for item in items[:MAX_PLAYLIST]:
            track = (item.get("item") or item.get("track")) if kind == "playlist" else item
            if not track:
                continue
            artists = ", ".join(a.get("name", "") for a in track.get("artists", []))
            title = str(track.get("name", ""))
            # Spotify supplies metadata only; playback is searched on YouTube, never ripped from Spotify.
            results.extend(await self._resolve_track(f"ytsearch1:{title} {artists}", requester_id))
        return results[:MAX_PLAYLIST]

    async def _ensure_music_voice(self, interaction: discord.Interaction):
        member = interaction.user
        if not isinstance(member, discord.Member):
            raise RuntimeError("This command can only be used in a server.")
        cfg = _settings(self.bot, interaction.guild_id)
        if not cfg.get("music", True):
            raise RuntimeError("Music is disabled in this server.")
        if await self.bot.is_owner(member):
            vc = interaction.guild.voice_client
            if vc and vc.is_connected():
                return vc
            candidates = [
                channel for channel in interaction.guild.voice_channels
                if channel.id not in cfg.get("excluded_channels", [])
                and channel.category_id not in cfg.get("excluded_categories", [])
                and channel.id != getattr(interaction.guild.afk_channel, "id", None)
                and any(not m.bot for m in channel.members)
                and channel.permissions_for(interaction.guild.me).connect
                and channel.permissions_for(interaction.guild.me).view_channel
            ]
            if not candidates:
                raise RuntimeError("No eligible voice channel currently has human members.")
            best = max(candidates, key=lambda channel: len([m for m in channel.members if not m.bot]))
            return await self._join(best, listen=True)
        if not member.voice or not member.voice.channel:
            raise RuntimeError("Join a voice channel first.")
        return await self._join(member.voice.channel, listen=True)

    def _can_control(self, interaction: discord.Interaction) -> bool:
        member = interaction.user
        vc = interaction.guild.voice_client if interaction.guild else None
        return isinstance(member, discord.Member) and (
            member.guild_permissions.manage_guild or (vc and member.voice and member.voice.channel == vc.channel)
        )

    @voice_group.command(name="join", description="Join your current voice channel")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def voice_join(self, interaction: discord.Interaction):
        if not isinstance(interaction.user, discord.Member) or not interaction.user.voice or not interaction.user.voice.channel:
            await interaction.response.send_message("Join a voice channel first.", ephemeral=True); return
        await interaction.response.defer(ephemeral=True)
        try:
            vc = await self._join(interaction.user.voice.channel, listen=True)
            await interaction.followup.send(f"Connected to **{vc.channel.name}**.", ephemeral=True)
        except Exception as exc:
            await interaction.followup.send(f"Could not join: {exc}", ephemeral=True)

    @voice_group.command(name="leave", description="Disconnect the voice bot")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def voice_leave(self, interaction: discord.Interaction):
        await interaction.response.send_message(
            "Automatic voice presence is enabled. The bot will stay in the busiest eligible voice channel and reconnect if disconnected.",
            ephemeral=True,
        )

    @voice_group.command(name="status", description="Show voice moderation and connection status")
    async def voice_status(self, interaction: discord.Interaction):
        cfg = _settings(self.bot, interaction.guild_id)
        vc = interaction.guild.voice_client
        stats = self.stats[interaction.guild_id]
        e = discord.Embed(title="PVPClub Empire • Voice Security", color=0x57D69A if vc else 0xF1C40F)
        e.add_field(name="Connection", value=vc.channel.mention if vc and vc.channel else "Disconnected", inline=True)
        e.add_field(name="Listening", value="Active" if vc and getattr(vc, "is_listening", lambda: False)() else "Inactive", inline=True)
        speech_key_present = bool(GROQ_API_KEY if TRANSCRIPTION_PROVIDER != "openai" else OPENAI_API_KEY)
        speech_provider = "OpenAI" if TRANSCRIPTION_PROVIDER == "openai" else "Groq"
        e.add_field(name="Speech service", value=f"{speech_provider} ready" if speech_key_present else f"MISSING {speech_provider.upper()}_API_KEY", inline=True)
        e.add_field(name="Receive support", value="Installed" if voice_recv else "MISSING voice-recv dependency", inline=True)
        e.add_field(name="Moderation", value="Enabled" if cfg.get("moderation") else "Disabled", inline=True)
        e.add_field(name="Segments", value=str(stats["segments"]), inline=True)
        e.add_field(name="Violations", value=str(stats["violations"]), inline=True)
        e.add_field(name="Timeouts", value=str(stats["timeouts"]), inline=True)
        await interaction.response.send_message(embed=e, ephemeral=True)

    @voice_group.command(name="diagnostics", description="Run owner-only voice moderation health checks")
    @app_commands.check(_is_bot_owner)
    async def voice_diagnostics(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        cfg = _settings(self.bot, interaction.guild_id)
        vc = guild.voice_client if guild else None
        stats = self.stats[interaction.guild_id]
        connected = bool(vc and vc.is_connected())
        listening = bool(connected and getattr(vc, "is_listening", lambda: False)())
        receive_installed = voice_recv is not None
        provider = "openai" if TRANSCRIPTION_PROVIDER == "openai" else "groq"
        key_present = bool(OPENAI_API_KEY if provider == "openai" else GROQ_API_KEY)
        api_test = "NOT TESTED"
        if not key_present:
            api_test = f"MISSING {provider.upper()}_API_KEY"
            self.api_health.update({"status": "missing_key", "last_error": f"{provider.upper()}_API_KEY is not configured"})
        else:
            try:
                # A one-second silent WAV verifies authentication, endpoint/model
                # access and current quota without recording or retaining a member's speech.
                await self._transcribe(bytes(PCM_RATE * PCM_CHANNELS * PCM_WIDTH), "en")
                api_test = "REQUEST ACCEPTED"
            except Exception as exc:
                api_test = f"FAILED: {str(exc)[:180]}"
        api_status = self.api_health.get("status", "not_checked")
        me = guild.me if guild else None
        permissions_ok = bool(me and me.guild_permissions.moderate_members)
        hierarchy_ok = bool(me and guild and me.top_role > guild.default_role)
        embed = discord.Embed(title="PVPClub Empire • Voice Diagnostics", color=0x5865F2)
        embed.add_field(name="Voice connection", value="ONLINE" if connected else "OFFLINE", inline=True)
        embed.add_field(name="Audio receiver", value="LISTENING" if listening else "NOT LISTENING", inline=True)
        embed.add_field(name="Receive library", value="INSTALLED" if receive_installed else "MISSING", inline=True)
        embed.add_field(name="Audio packets", value=str(stats["audio_packets"]), inline=True)
        embed.add_field(name="Audio segments", value=str(stats["segments"]), inline=True)
        embed.add_field(name="Successful transcriptions", value=str(stats["transcriptions"]), inline=True)
        embed.add_field(name=f"{provider.title()} diagnostic", value=api_test[:1024], inline=False)
        embed.add_field(name="API status", value=str(api_status).upper(), inline=True)
        embed.add_field(name="Quota", value="EXCEEDED" if self.api_health.get("quota_exceeded") else "NOT REPORTED AS EXCEEDED" if api_test == "REQUEST ACCEPTED" else "UNKNOWN", inline=True)
        embed.add_field(name="API errors", value=str(stats["api_errors"]), inline=True)
        embed.add_field(name="Last audio", value=str(stats["last_audio"] or "Never"), inline=False)
        embed.add_field(name="Last transcription", value=str(stats["last_transcription"] or "Never"), inline=False)
        embed.add_field(name="Last API error", value=str(self.api_health.get("last_error") or "None")[:1000], inline=False)
        embed.add_field(name="Moderate Members", value="OK" if permissions_ok else "MISSING", inline=True)
        embed.add_field(name="Role hierarchy", value="CHECKED" if hierarchy_ok else "CHECK REQUIRED", inline=True)
        embed.set_footer(text="The diagnostic sends one second of silence to verify the selected transcription API. No member audio is used.")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @voice_group.command(name="blacklist-channel", description="Exclude a voice channel from automatic joining")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def voice_blacklist(self, interaction: discord.Interaction, channel: discord.VoiceChannel):
        cfg = _settings(self.bot, interaction.guild_id)
        if channel.id not in cfg["excluded_channels"]:
            cfg["excluded_channels"].append(channel.id)
        await _save(self.bot)
        await interaction.response.send_message(f"Excluded {channel.mention}.", ephemeral=True)

    @voice_group.command(name="whitelist-channel", description="Allow a voice channel for automatic joining")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def voice_whitelist(self, interaction: discord.Interaction, channel: discord.VoiceChannel):
        cfg = _settings(self.bot, interaction.guild_id)
        cfg["excluded_channels"] = [x for x in cfg["excluded_channels"] if x != channel.id]
        await _save(self.bot)
        await interaction.response.send_message(f"Allowed {channel.mention}.", ephemeral=True)

    @voice_group.command(name="log-channel", description="Set the voice moderation log channel")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def voice_log_channel(self, interaction: discord.Interaction, channel: discord.TextChannel):
        cfg = _settings(self.bot, interaction.guild_id)
        cfg["log_channel_id"] = channel.id
        await _save(self.bot)
        await interaction.response.send_message(f"Voice logs will be sent to {channel.mention}.", ephemeral=True)

    @voice_group.command(name="alert-channel", description="Set the urgent voice moderation alert channel")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def voice_alert_channel(self, interaction: discord.Interaction, channel: discord.TextChannel):
        cfg = _settings(self.bot, interaction.guild_id)
        cfg["alert_channel_id"] = channel.id
        await _save(self.bot)
        await interaction.response.send_message(f"Urgent voice alerts will be sent to {channel.mention}.", ephemeral=True)

    @voice_group.command(name="dashboard", description="Show voice moderation system health")
    async def voice_dashboard(self, interaction: discord.Interaction):
        cfg = _settings(self.bot, interaction.guild_id)
        vc = interaction.guild.voice_client
        stats = self.stats[interaction.guild_id]
        e = discord.Embed(title="PVPClub Empire • Voice Security Operations", color=0x5865F2)
        e.add_field(name="Status", value="🟢 Connected" if vc else "🟠 Disconnected", inline=True)
        e.add_field(name="Channel", value=vc.channel.name if vc and vc.channel else "None", inline=True)
        e.add_field(name="Monitoring", value="🟢 Active" if cfg.get("moderation") and vc and vc.is_listening() else "🔴 Inactive", inline=True)
        e.add_field(name="Transcriptions", value=str(stats["segments"]), inline=True)
        e.add_field(name="Violations", value=str(stats["violations"]), inline=True)
        e.add_field(name="Timeouts", value=str(stats["timeouts"]), inline=True)
        e.set_footer(text="Raw voice audio is not retained.")
        await interaction.response.send_message(embed=e, ephemeral=True)

    @mod_group.command(name="history", description="Show recent voice moderation actions for a member")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def voice_history(self, interaction: discord.Interaction, user: discord.Member):
        pool = self._pool()
        if not pool:
            await interaction.response.send_message("Persistent incident history is unavailable.", ephemeral=True); return
        rows = await pool.fetch("""SELECT category,confidence,action,created_at FROM pvpclub_voice_incidents
            WHERE guild_id=$1 AND user_id=$2 ORDER BY created_at DESC LIMIT 10""", interaction.guild_id, user.id)
        e = discord.Embed(title=f"Voice history • {user}", color=0x5865F2)
        if not rows:
            e.description = "No recorded incidents."
        else:
            e.description = "\n".join(f"• **{r['category']}** — {r['action']} ({discord.utils.format_dt(r['created_at'], style='R')})" for r in rows)
        await interaction.response.send_message(embed=e, ephemeral=True)

    @mod_group.command(name="review", description="Review the latest voice moderation incidents")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def voice_review(self, interaction: discord.Interaction):
        pool = self._pool()
        if not pool:
            await interaction.response.send_message("Persistent incident history is unavailable.", ephemeral=True); return
        rows = await pool.fetch("""SELECT user_id,category,confidence,action,created_at FROM pvpclub_voice_incidents
            WHERE guild_id=$1 ORDER BY created_at DESC LIMIT 10""", interaction.guild_id)
        e = discord.Embed(title="Recent voice moderation incidents", color=0xE67E22)
        e.description = "\\n".join(
            f"• <@{r['user_id']}> — **{r['category']}** ({r['confidence']:.0%}) · {r['action']} · {discord.utils.format_dt(r['created_at'], style='R')}"
            for r in rows
        ) if rows else "No incidents recorded."
        await interaction.response.send_message(embed=e, ephemeral=True)

    @mod_group.command(name="stats", description="Show voice moderation totals")
    @app_commands.checks.has_permissions(manage_messages=True)
    async def voice_stats(self, interaction: discord.Interaction):
        s = self.stats[interaction.guild_id]
        await interaction.response.send_message(f"Segments: **{s['segments']}** • Violations: **{s['violations']}** • Timeouts: **{s['timeouts']}**", ephemeral=True)

    @mod_group.command(name="exempt-add", description="Exempt a role from automatic voice timeouts")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def voice_exempt_add(self, interaction: discord.Interaction, role: discord.Role):
        cfg = _settings(self.bot, interaction.guild_id)
        if role.id not in cfg["exempt_roles"]:
            cfg["exempt_roles"].append(role.id)
        await _save(self.bot)
        await interaction.response.send_message(f"{role.mention} is now exempt.", ephemeral=True)

    @mod_group.command(name="exempt-remove", description="Remove a role voice moderation exemption")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def voice_exempt_remove(self, interaction: discord.Interaction, role: discord.Role):
        cfg = _settings(self.bot, interaction.guild_id)
        cfg["exempt_roles"] = [x for x in cfg["exempt_roles"] if x != role.id]
        await _save(self.bot)
        await interaction.response.send_message(f"{role.mention} is no longer exempt.", ephemeral=True)

    @app_commands.command(name="play", description="Play a YouTube track/playlist or Spotify playlist metadata")
    @app_commands.check(_is_bot_owner)
    @app_commands.describe(query="YouTube URL, Spotify URL, or search terms")
    async def play(self, interaction: discord.Interaction, query: str):
        await interaction.response.defer()
        try:
            vc = await self._ensure_music_voice(interaction)
            if query.startswith("https://open.spotify.com/"):
                tracks = await self._spotify_tracks(query, interaction.user.id)
            else:
                tracks = await self._resolve_track(query, interaction.user.id)
            if not tracks:
                await interaction.followup.send("I couldn't find playable tracks."); return
            state = self.music[interaction.guild_id]
            async with state.lock:
                room = MAX_QUEUE - len(state.queue) - (1 if state.current else 0)
                state.queue.extend(tracks[:max(0, room)])
                state.text_channel_id = interaction.channel_id
                start = state.current is None
            await interaction.followup.send(f"Added **{min(len(tracks), max(0, room))}** track(s) to the queue.")
            if start:
                await self._start_next(interaction.guild)
        except Exception as exc:
            await interaction.followup.send(f"Playback failed: {exc}")

    @music_group.command(name="pause", description="Pause the current song")
    async def pause(self, interaction: discord.Interaction):
        vc = interaction.guild.voice_client
        if not self._can_control(interaction) or not vc or not vc.is_playing():
            await interaction.response.send_message("Join my voice channel to control music.", ephemeral=True); return
        vc.pause(); await interaction.response.send_message("⏸️ Paused.")

    @music_group.command(name="resume", description="Resume playback")
    async def resume(self, interaction: discord.Interaction):
        vc = interaction.guild.voice_client
        if not self._can_control(interaction) or not vc or not vc.is_paused():
            await interaction.response.send_message("Join my voice channel to control music.", ephemeral=True); return
        vc.resume(); await interaction.response.send_message("▶️ Resumed.")

    @music_group.command(name="skip", description="Skip the current song")
    async def skip(self, interaction: discord.Interaction):
        vc = interaction.guild.voice_client
        if not self._can_control(interaction) or not vc:
            await interaction.response.send_message("Join my voice channel to control music.", ephemeral=True); return
        vc.stop(); await interaction.response.send_message("⏭️ Skipped.")

    @music_group.command(name="stop", description="Stop playback and clear the queue")
    async def stop(self, interaction: discord.Interaction):
        vc = interaction.guild.voice_client
        if not self._can_control(interaction):
            await interaction.response.send_message("Join my voice channel to control music.", ephemeral=True); return
        state = self.music[interaction.guild_id]
        state.queue.clear(); state.current = None
        if vc: vc.stop()
        await interaction.response.send_message("⏹️ Playback stopped and queue cleared.")

    @music_group.command(name="queue", description="Show the upcoming music queue")
    async def queue(self, interaction: discord.Interaction):
        state = self.music[interaction.guild_id]
        e = discord.Embed(title="🎵 PVPClub Empire Music Queue", color=0x5865F2)
        e.description = f"**Now playing:** {state.current.title if state.current else 'Nothing'}"
        if state.queue:
            e.add_field(name="Up next", value="\n".join(f"{i}. {t.title[:80]}" for i,t in enumerate(list(state.queue)[:15],1)), inline=False)
        else:
            e.add_field(name="Up next", value="Queue is empty.", inline=False)
        await interaction.response.send_message(embed=e, ephemeral=True)

    @music_group.command(name="nowplaying", description="Show the current track")
    async def nowplaying(self, interaction: discord.Interaction):
        state = self.music[interaction.guild_id]
        if not state.current:
            await interaction.response.send_message("Nothing is playing.", ephemeral=True); return
        t = state.current
        elapsed = max(0, int(time.monotonic()-state.started_at))
        e = discord.Embed(title="🎵 Now Playing", description=f"[{t.title}]({t.webpage_url})", color=0x5865F2)
        total = f"{t.duration//60:02}:{t.duration%60:02}" if t.duration else "LIVE"
        e.add_field(name="Progress", value=f"{elapsed//60:02}:{elapsed%60:02} / {total}")
        e.add_field(name="Queue", value=str(len(state.queue)))
        if t.thumbnail: e.set_thumbnail(url=t.thumbnail)
        await interaction.response.send_message(embed=e)

    @music_group.command(name="volume", description="Set music volume from 0 to 100")
    async def volume(self, interaction: discord.Interaction, percent: app_commands.Range[int,0,100]):
        if not self._can_control(interaction):
            await interaction.response.send_message("Join my voice channel to control music.", ephemeral=True); return
        state = self.music[interaction.guild_id]
        state.volume = percent / 100
        vc = interaction.guild.voice_client
        if vc and isinstance(vc.source, discord.PCMVolumeTransformer):
            vc.source.volume = state.volume
        await interaction.response.send_message(f"🔊 Volume set to **{percent}%**.")

    @music_group.command(name="shuffle", description="Shuffle upcoming tracks")
    async def shuffle(self, interaction: discord.Interaction):
        if not self._can_control(interaction):
            await interaction.response.send_message("Join my voice channel to control music.", ephemeral=True); return
        state = self.music[interaction.guild_id]
        items = list(state.queue); random.shuffle(items); state.queue = deque(items)
        await interaction.response.send_message("🔀 Queue shuffled.")

    @music_group.command(name="loop", description="Set loop mode: off, track, or queue")
    @app_commands.choices(mode=[
        app_commands.Choice(name="Off", value="off"),
        app_commands.Choice(name="Track", value="track"),
        app_commands.Choice(name="Queue", value="queue"),
    ])
    async def loop(self, interaction: discord.Interaction, mode: app_commands.Choice[str]):
        if not self._can_control(interaction):
            await interaction.response.send_message("Join my voice channel to control music.", ephemeral=True); return
        self.music[interaction.guild_id].loop_mode = mode.value
        await interaction.response.send_message(f"🔁 Loop mode: **{mode.name}**.")

    @music_group.command(name="remove", description="Remove a track from the upcoming queue")
    async def remove(self, interaction: discord.Interaction, position: app_commands.Range[int, 1, MAX_QUEUE]):
        if not self._can_control(interaction):
            await interaction.response.send_message("Join my voice channel to control music.", ephemeral=True); return
        state = self.music[interaction.guild_id]
        if position > len(state.queue):
            await interaction.response.send_message("That queue position does not exist.", ephemeral=True); return
        items = list(state.queue)
        removed = items.pop(position - 1)
        state.queue = deque(items)
        await interaction.response.send_message(f"Removed **{removed.title}**.")

    @music_group.command(name="playnext", description="Put a YouTube URL or search result next in the queue")
    @app_commands.check(_is_bot_owner)
    async def playnext(self, interaction: discord.Interaction, query: str):
        await interaction.response.defer()
        if not self._can_control(interaction):
            await interaction.followup.send("Join my voice channel to control music.", ephemeral=True); return
        try:
            tracks = await self._resolve_track(query, interaction.user.id)
            if not tracks:
                await interaction.followup.send("No playable track found."); return
            self.music[interaction.guild_id].queue.appendleft(tracks[0])
            await interaction.followup.send(f"Queued **{tracks[0].title}** next.")
        except Exception as exc:
            await interaction.followup.send(f"Could not queue that track: {exc}")

    @music_group.command(name="seek", description="Seek within the currently playing track")
    async def seek(self, interaction: discord.Interaction, seconds: app_commands.Range[int, 0, 86400]):
        await interaction.response.send_message("Seeking is not available with the current live-stream FFmpeg source. Use skip to move to another track.", ephemeral=True)

    @music_group.command(name="join", description="Join your current voice channel for music")
    async def music_join(self, interaction: discord.Interaction):
        if not isinstance(interaction.user, discord.Member) or not interaction.user.voice or not interaction.user.voice.channel:
            await interaction.response.send_message("Join a voice channel first.", ephemeral=True); return
        try:
            await self._join(interaction.user.voice.channel, listen=True)
            await interaction.response.send_message(f"Joined **{interaction.user.voice.channel.name}**.")
        except Exception as exc:
            await interaction.response.send_message(f"Could not join: {exc}", ephemeral=True)

    @music_group.command(name="clear", description="Clear upcoming tracks")
    async def clear(self, interaction: discord.Interaction):
        if not self._can_control(interaction):
            await interaction.response.send_message("Join my voice channel to control music.", ephemeral=True); return
        self.music[interaction.guild_id].queue.clear()
        await interaction.response.send_message("Queue cleared.")

    @music_group.command(name="leave", description="Leave your current voice channel")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def music_leave(self, interaction: discord.Interaction):
        vc = interaction.guild.voice_client
        if vc: await vc.disconnect(force=True)
        await interaction.response.send_message("Left voice.")

    @music_group.command(name="lyrics", description="Lyrics lookup is not configured")
    async def lyrics(self, interaction: discord.Interaction):
        await interaction.response.send_message("Lyrics lookup is not enabled yet; no unlicensed lyrics source is configured.", ephemeral=True)


async def setup(bot: commands.Bot):
    cog = VoiceMusicCog(bot)
    await bot.add_cog(cog)
