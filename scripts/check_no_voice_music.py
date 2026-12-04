"""Ensure the removed music/voice-moderation extension cannot be loaded again."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXTENSIONS = ROOT / "extensions"
MAIN = (ROOT / "main.py").read_text(encoding="utf-8")
REQUIREMENTS = (ROOT / "requirements.txt").read_text(encoding="utf-8").casefold()

if (EXTENSIONS / "voice_music.py").exists():
    raise SystemExit("The removed extensions/voice_music.py file must not be restored.")
if "extensions.voice_music" in MAIN or "VoiceMusicCog" in MAIN:
    raise SystemExit("main.py must not load or reference the old voice/music extension.")

for dependency in ("discord-ext-voice-recv", "voice-recv-dave", "davey", "yt-dlp"):
    if dependency in REQUIREMENTS:
        raise SystemExit(f"Unneeded voice/music dependency remains: {dependency}")

print("Old voice moderation, automatic voice joining and music extension remain removed.")
