"""Split a meeting's recording files into the parts that were recorded one by one.

Stopping and restarting a recording gives one set of files for each part.
"""

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from zoom_backend.zoom_client import pick_transcript_file

_SPEAKER_LABEL = re.compile(r"^Speaker (\d+):", re.MULTILINE)


@dataclass
class Part:
    """One continuous stretch of a recording."""

    file: dict[str, Any]
    # All files of this part, best first. `file` is the one in use.
    formats: list[dict[str, Any]] = field(default_factory=list)
    path: str = ""
    transcript: str = ""
    segments: list[dict[str, Any]] = field(default_factory=list)
    # None until a Zoom transcript for this part was read.
    names: dict[str, str] | None = None

    def renumber_speakers(self, first: int) -> int:
        """Add `first` to all speaker numbers and return the next free number.

        Speaker 0 of one part is not Speaker 0 of the next one.
        """
        numbers = {int(number) for number in _SPEAKER_LABEL.findall(self.transcript)}
        numbers.update(segment["speaker"] for segment in self.segments)
        self.transcript = _SPEAKER_LABEL.sub(
            lambda label: f"Speaker {int(label[1]) + first}:", self.transcript
        )
        self.segments = [
            {**segment, "speaker": segment["speaker"] + first}
            for segment in self.segments
        ]
        return first + max(numbers, default=-1) + 1

    def own_cues(
        self, cues: list[dict[str, Any]], offset: float
    ) -> list[dict[str, Any]]:
        """Return the cues spoken in this part, timed from its start.

        One transcript can cover the whole meeting. `offset` is where this part
        starts in it.
        """
        start = recording_start(self.file)
        end = parse_zoom_time(self.file.get("recording_end"))
        length = (end - start).total_seconds() if start and end else float("inf")
        shifted = [
            {**cue, "start": cue["start"] - offset, "end": cue["end"] - offset}
            for cue in cues
        ]
        return [cue for cue in shifted if cue["end"] > 0 and cue["start"] < length]


def parse_zoom_time(value: str | None) -> datetime | None:
    try:
        parsed = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def recording_start(file: dict[str, Any]) -> datetime | None:
    return parse_zoom_time(file.get("recording_start"))


def _same_time(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Tell if two files share a start, or most of the shorter one's time.

    Parts recorded one after the other can overlap by a moment.
    """
    a_start, b_start = recording_start(a), recording_start(b)
    if not a_start or not b_start:
        return False
    a_end = parse_zoom_time(a.get("recording_end")) or a_start
    b_end = parse_zoom_time(b.get("recording_end")) or b_start
    shared = min(a_end, b_end) - max(a_start, b_start)
    return a_start == b_start or shared > min(a_end - a_start, b_end - b_start) / 2


def _is_same_file(a: dict[str, Any], b: dict[str, Any]) -> bool:
    key = "id" if a.get("id") and b.get("id") else "download_url"
    return bool(a.get(key)) and a.get(key) == b.get(key)


def is_same_recording(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Tell if two files are one file, or two formats of the same part."""
    return _is_same_file(a, b) or _same_time(a, b)


def merge_files(
    known: list[dict[str, Any]], newer: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Update a list of files. Zoom's answers can lack files or details for a while."""
    if not newer:
        return known
    merged = [dict(file) for file in newer]
    for old in known:
        match = next((file for file in merged if _is_same_file(file, old)), None)
        if match is not None:
            match.update({k: v for k, v in old.items() if not match.get(k)})
        elif old.get("id") or recording_start(old):
            merged.append(old)
    return merged


def _is_audio(file: dict[str, Any]) -> bool:
    return file.get("recording_type") == "audio_only"


def _is_another_part(file: dict[str, Any], part: dict[str, Any]) -> bool:
    """Tell if a file is a different part, not another format of the same one."""
    if _is_same_file(file, part):
        return False
    if _is_audio(file) and _is_audio(part):
        return recording_start(file) is None or recording_start(
            file
        ) != recording_start(part)
    if not recording_start(file) or not recording_start(part):
        return False
    return not _same_time(file, part)


def split_into_parts(media: list[dict[str, Any]]) -> list[Part]:
    """Group files by part, in the order of recording.

    Prefer files that Zoom has finished, then those with a start, then audio.
    Files without a start go last.
    """
    parts: list[Part] = []
    preferred = sorted(
        media,
        key=lambda f: (
            f.get("status") == "processing",
            recording_start(f) is None,
            not _is_audio(f),
        ),
    )
    for file in preferred:
        if all(_is_another_part(file, part.file) for part in parts):
            parts.append(Part(file, formats=[file]))
            continue
        for part in parts:
            if is_same_recording(file, part.file):
                part.formats.append(file)
                break
    last = datetime.max.replace(tzinfo=UTC)
    parts.sort(key=lambda part: recording_start(part.file) or last)
    return parts


def label_names(parts: list[Part]) -> dict[str, str]:
    """Return a label for each named speaker of the meeting.

    The same name in two parts is one person, unless two people share that name
    in any part. Then nobody can tell who is who, so each speaker gets a number.
    """
    names: dict[str, str] = {}
    shared: set[str] = set()
    for part in parts:
        in_part = list((part.names or {}).values())
        shared.update(name for name in in_part if in_part.count(name) > 1)
        names.update(part.names or {})
    counts: Counter[str] = Counter()
    for speaker, name in names.items():
        if name in shared:
            counts[name] += 1
            names[speaker] = f"{name} ({counts[name]})"
    return names


def find_part_transcript(
    part: Part, files: list[dict[str, Any]]
) -> tuple[dict[str, Any] | None, float]:
    """Find Zoom's transcript of one of several parts.

    Also return how many seconds after the transcript's zero the part starts.
    Without a match in time, no transcript is better than one of another part.
    """
    start = recording_start(part.file)
    file = pick_transcript_file([f for f in files if _same_time(f, part.file)])
    if not file:
        return None, 0.0
    return file, (start - recording_start(file)).total_seconds()
