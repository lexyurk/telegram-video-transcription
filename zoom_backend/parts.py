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


def parse_zoom_time(value: str | None) -> datetime | None:
    try:
        parsed = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _start(file: dict[str, Any]) -> datetime | None:
    return parse_zoom_time(file.get("recording_start"))


def _same_time(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Tell if two files share a start, or most of the shorter one's time.

    Parts recorded one after the other can overlap by a moment.
    """
    a_start, b_start = _start(a), _start(b)
    if not a_start or not b_start:
        return False
    a_end = parse_zoom_time(a.get("recording_end")) or a_start
    b_end = parse_zoom_time(b.get("recording_end")) or b_start
    shared = min(a_end, b_end) - max(a_start, b_start)
    return a_start == b_start or shared > min(a_end - a_start, b_end - b_start) / 2


def _is_audio(file: dict[str, Any]) -> bool:
    return file.get("recording_type") == "audio_only"


def _is_another_part(file: dict[str, Any], part: dict[str, Any]) -> bool:
    """Tell if a file is a different part, not another format of the same one."""
    if _is_audio(file) and _is_audio(part):
        return _start(file) is None or _start(file) != _start(part)
    if not _start(file) or not _start(part):
        return False
    return not _same_time(file, part)


def split_into_parts(media: list[dict[str, Any]]) -> list[Part]:
    """Return one file per part in the order of recording.

    Prefer files that Zoom has finished, then audio. Files without a start go last.
    """
    files: list[dict[str, Any]] = []
    for file in sorted(
        media, key=lambda f: (f.get("status") == "processing", not _is_audio(f))
    ):
        if all(_is_another_part(file, part) for part in files):
            files.append(file)
    files.sort(key=lambda f: _start(f) or datetime.max.replace(tzinfo=UTC))
    return [Part(file) for file in files]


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
    start = _start(part.file)
    file = pick_transcript_file([f for f in files if _same_time(f, part.file)])
    if not file:
        return None, 0.0
    return file, (start - _start(file)).total_seconds()
