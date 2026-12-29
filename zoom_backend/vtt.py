"""Parse Zoom VTT transcripts and match their speaker names to diarized segments."""

import re
from collections import defaultdict
from typing import Any

_TIMESTAMP = r"(?:\d{2}:)?\d{2}:\d{2}\.\d{3}"
_CUE_TIME = re.compile(rf"^({_TIMESTAMP})\s+-->\s+({_TIMESTAMP})")
_NAMED_CUE = re.compile(r"^([^:]{1,60}):\s*(.*)$")
_GENERIC_SPEAKER = re.compile(r"^(?:Speaker|Спикер)\s*\d+$", re.IGNORECASE)


def _seconds(timestamp: str) -> float:
    """Convert HH:MM:SS.mmm or MM:SS.mmm to seconds."""
    total = 0.0
    for part in timestamp.split(":"):
        total = total * 60 + float(part)
    return total


def parse_vtt(vtt_text: str) -> list[dict[str, Any]]:
    """Return cues as {start, end, text, name}; name is None without a "Name:" prefix."""
    cues = []
    lines = iter(vtt_text.splitlines())
    for line in lines:
        timing = _CUE_TIME.match(line.strip())
        if not timing:
            continue
        text_lines = []
        for text_line in lines:
            if not text_line.strip():
                break
            text_lines.append(text_line.strip())
        # Zoom can prefix a speaker with ">> Name:".
        text = re.sub(r"^>+\s*", "", " ".join(text_lines))
        name = None
        named = _NAMED_CUE.match(text)
        if named and not _GENERIC_SPEAKER.match(named[1].strip()):
            name, text = named[1].strip(), named[2].strip()
        cues.append(
            {
                "start": _seconds(timing[1]),
                "end": _seconds(timing[2]),
                "text": text,
                "name": name,
            }
        )
    return cues


def _match_at_offset(
    segments: list[dict[str, Any]], cues: list[dict[str, Any]], offset: float
) -> tuple[dict[str, str], float]:
    """Give each speaker the name it overlaps longest; return the total overlap too."""
    overlaps: dict[int, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for segment in segments:
        start, end = segment["start"] + offset, segment["end"] + offset
        # Keep speakers in the order they first speak, even before a cue matches.
        durations = overlaps[segment["speaker"]]
        for cue in cues:
            overlap = min(end, cue["end"]) - max(start, cue["start"])
            if cue["name"] and overlap > 0:
                durations[cue["name"]] += overlap
    names = {}
    total = 0.0
    for speaker, durations in overlaps.items():
        if not durations:
            continue
        name = max(durations, key=durations.__getitem__)
        names[str(speaker)] = name
        total += durations[name]
    return names, total


def match_speaker_names(
    segments: list[dict[str, Any]],
    cues: list[dict[str, Any]],
    offset_hint: float | None = None,
) -> dict[str, str]:
    """Map diarized speaker IDs to VTT names.

    The recording and the VTT can start at different times. When nothing overlaps
    as is, try offsets in 1 s steps: +-120 s around the hint, or +-30 s without one.
    """
    names, _ = _match_at_offset(segments, cues, 0.0)
    if names or not segments or not cues:
        return names
    center, radius = (0.0, 30) if offset_hint is None else (offset_hint, 120)
    best_total = 0.0
    for step in range(-radius, radius + 1):
        candidate, total = _match_at_offset(segments, cues, center + step)
        if total > best_total:
            names, best_total = candidate, total
    return names
