"""Small deterministic tests for voice moderation text normalization."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from extensions.voice_music import _is_slur


def main():
    positives = [
        "nigger", "NIGGA", "niggas", "n-i-g-g-e-r", "n i g g e r",
        "n1gg3r", "you said nigga",
    ]
    negatives = [
        "Niger", "Nigerian", "snigger", "bigger", "moderation discussion",
        "night gaming", "nothing bigger",
    ]
    for sample in positives:
        assert _is_slur(sample), f"Expected detection: {sample!r}"
    for sample in negatives:
        assert not _is_slur(sample), f"Unexpected false positive: {sample!r}"
    print("Voice moderation text checks passed.")


if __name__ == "__main__":
    main()
