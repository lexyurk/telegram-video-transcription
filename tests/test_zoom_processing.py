import asyncio
import io
from functools import partial
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from loguru import logger

from zoom_backend import app as backend
from zoom_backend.parts import (
    Part,
    find_part_transcript,
    parse_zoom_time,
    split_into_parts,
)
from zoom_backend.telegram_sender import send_message
from zoom_backend.vtt import match_speaker_names
from zoom_backend.zoom_client import download_audio, fetch_recording

VTT = "WEBVTT\n\n1\n00:00:00.000 --> 00:00:05.000\nAlice: Hello there everyone\n"
VTT_FILE = {"file_type": "TRANSCRIPT", "download_url": "https://zoom.us/names.vtt"}
SEGMENTS = [{"start": 0.0, "end": 5.0, "speaker": 0, "text": "Hello there everyone"}]


def _http(handler):
    return patch(
        "httpx.AsyncClient",
        partial(httpx.AsyncClient, transport=httpx.MockTransport(handler)),
    )


async def _names(recording, *refetched):
    """Look up names while Zoom's metadata changes between attempts."""
    download = AsyncMock(return_value=VTT)
    with (
        patch.object(backend, "fetch_recording", AsyncMock(side_effect=refetched)),
        patch.object(backend, "download_text", download),
        patch("asyncio.sleep", AsyncMock()),
    ):
        part = Part({}, segments=SEGMENTS)
        await backend._names_from_zoom_transcripts(
            recording, [part], True, "access", "uuid"
        )
    return part.names, download


@pytest.mark.asyncio
async def test_late_transcript_uses_first_download_token_and_newer_metadata():
    recording = {"download_access_token": "download", "topic": "Old"}
    names, download = await _names(
        recording,
        ValueError("empty response body"),
        {"recording_files": [VTT_FILE], "topic": "New", "start_time": ""},
    )
    assert names == {"0": "Alice"}
    download.assert_awaited_once_with(VTT_FILE["download_url"], "download")
    assert recording["topic"] == "New"


@pytest.mark.asyncio
async def test_webhook_fills_missing_recording_details():
    webhook = {"recording_files": [], "topic": "Planning", "start_time": "2026-02-05"}
    fetched = {"recording_files": [A], "start_time": ""}
    with patch.object(backend, "fetch_recording", AsyncMock(return_value=fetched)):
        recording = await backend._load_recording("access", "uuid", webhook)
    assert recording == {**webhook, "recording_files": [A]}


def test_names_keep_the_order_speakers_first_spoke():
    segments = [
        {"start": 0, "end": 1, "speaker": 0},
        {"start": 2, "end": 3, "speaker": 1},
        {"start": 4, "end": 5, "speaker": 0},
    ]
    cues = [{"start": 2, "end": 5, "name": "Sam", "text": ""}]
    assert list(match_speaker_names(segments, cues)) == ["0", "1"]


def _disconnect(request):
    raise httpx.RemoteProtocolError("Server disconnected", request=request)


@pytest.mark.parametrize(
    "handler",
    [
        lambda request: httpx.Response(429),
        lambda request: httpx.Response(302),
        _disconnect,
    ],
)
@pytest.mark.asyncio
async def test_telegram_failures_are_raised_and_logged_without_the_token(handler):
    log = io.StringIO()
    # Even a log handler that prints variables must not show the token.
    handler_id = logger.add(log, diagnose=True, backtrace=True)
    try:
        with (
            _http(handler),
            patch(
                "zoom_backend.telegram_sender.get_settings",
                return_value=MagicMock(telegram_bot_token="123:SECRET"),
            ),
            pytest.raises(RuntimeError) as error,
        ):
            try:
                await send_message(1, "hi")
            except RuntimeError:
                logger.exception("failed")
                raise
    finally:
        logger.remove(handler_id)
    assert "failed" in log.getvalue()
    assert "SECRET" not in str(error.value) + log.getvalue()


@pytest.mark.asyncio
async def test_null_recording_metadata_is_an_error():
    with (
        _http(lambda request: httpx.Response(200, content=b"null")),
        pytest.raises(ValueError),
    ):
        await fetch_recording("access", "uuid")


@pytest.mark.parametrize("value", [1767348000, None, "", "soon"])
def test_unreadable_start_time_is_ignored(value):
    assert parse_zoom_time(value) is None


@pytest.mark.asyncio
async def test_download_tries_query_token_after_redirect_without_location(
    tmp_path, monkeypatch
):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))

    def handler(request):
        if "access_token" in request.url.params:
            return httpx.Response(200, content=b"audio")
        return httpx.Response(302)

    with _http(handler):
        path = await download_audio("https://zoom.us/rec", "token")
    with open(path, "rb") as audio:
        assert audio.read() == b"audio"


@pytest.mark.asyncio
async def test_stalled_download_ends(monkeypatch):
    monkeypatch.setattr("zoom_backend.zoom_client.DOWNLOAD_TIMEOUT", 0.2)

    async def stall(reader, writer):
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nstart")
        await reader.read()
        writer.close()

    async with await asyncio.start_server(stall, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        with pytest.raises(httpx.ReadTimeout):
            async with asyncio.timeout(5):
                await download_audio(f"http://127.0.0.1:{port}/rec", "token")


def _file(name, kind, start, end=None):
    day = "2026-02-05T"
    return {
        "id": name,
        "recording_type": kind,
        "recording_start": start and f"{day}{start}Z",
        "recording_end": end and f"{day}{end}Z",
    }


A = _file("A", "audio_only", "10:00:00", "10:10:00")
B = _file("B", "audio_only", "10:15:00", "10:25:00")
VIDEO_A = _file("video A", "active_speaker", "10:00:00", "10:10:00")
VIDEO_B = _file("video B", "active_speaker", "10:15:00", "10:25:00")
UNTIMED = _file("untimed", "audio_only", None)


@pytest.mark.parametrize(
    "media, expected",
    [
        ([VIDEO_A, A], ["A"]),
        ([VIDEO_A, _file("gallery", "gallery_view", "10:00:00")], ["video A"]),
        ([B, VIDEO_B, VIDEO_A, A], ["A", "B"]),
        ([VIDEO_B, VIDEO_A], ["video A", "video B"]),
        # Zoom made no audio file for one part.
        ([B, VIDEO_B, VIDEO_A], ["video A", "B"]),
        # The formats of one part can differ by a moment.
        ([A, _file("late video", "active_speaker", "10:00:01", "10:10:01")], ["A"]),
        ([A, _file("next", "audio_only", "10:10:00", "10:12:00")], ["A", "next"]),
        ([A, _file("next", "gallery_view", "10:10:00", "10:12:00")], ["A", "next"]),
        ([_file("next", "audio_only", "10:10:00"), VIDEO_A], ["video A", "next"]),
        ([A, dict(A, id="copy")], ["A"]),
        # Parts that follow each other can overlap by a moment.
        ([A, _file("next", "gallery_view", "10:09:59", "10:12:00")], ["A", "next"]),
        ([UNTIMED, B, A], ["A", "B", "untimed"]),
        ([dict(A, status="processing"), VIDEO_A], ["video A"]),
        # Without times, only audio files are known to be separate parts.
        ([B, UNTIMED, VIDEO_A], ["B", "untimed"]),
        ([_file("v1", "gallery_view", None), VIDEO_A], ["v1"]),
    ],
)
def test_each_part_of_a_recording_is_used_once_in_order(media, expected):
    assert [part.file["id"] for part in split_into_parts(media)] == expected


def test_transcript_of_the_whole_meeting_names_the_right_part():
    whole = dict(_file("vtt", None, "10:00:00", "10:25:00"), file_type="TRANSCRIPT")
    assert find_part_transcript(Part(B), [whole]) == (whole, 900.0)
    first = dict(whole, recording_end="2026-02-05T10:15:01Z")
    assert find_part_transcript(Part(B), [first]) == (None, 0.0)


def test_transcript_with_the_same_start_wins_over_one_that_ends_late():
    late = dict(_file("vtt A", None, "10:00:00", "10:15:01"), file_type="TRANSCRIPT")
    own = dict(_file("vtt B", None, "10:15:00", "10:25:00"), file_type="TRANSCRIPT")
    assert find_part_transcript(Part(B), [late, own]) == (own, 0.0)


def test_part_uses_only_names_spoken_during_it():
    times = {"before": 890, "first": 899, "last": 1499, "after": 1501}
    cues = [{"start": t, "end": t + 5, "name": name} for name, t in times.items()]
    own = Part(B).own_cues(cues, 900.0)
    assert [(cue["name"], cue["start"]) for cue in own] == [
        ("first", -1),
        ("last", 599),
    ]


@pytest.mark.parametrize(
    "early",
    [
        httpx.ConnectTimeout("slow"),
        {"recording_files": []},
        {"recording_files": [VTT_FILE]},
        {"recording_files": [A]},
        {"recording_files": [A, {**B, "status": "processing"}]},
        {"recording_files": [A, {**B, **VTT_FILE, "recording_type": None}]},
    ],
)
@pytest.mark.asyncio
async def test_waits_until_zoom_lists_every_part_of_the_event(early):
    event = {"recording_files": [B], "topic": "", "start_time": ""}
    full = {"recording_files": [A, B]}
    with (
        patch.object(backend, "fetch_recording", AsyncMock(side_effect=[early, full])),
        patch("asyncio.sleep", AsyncMock()) as sleep,
    ):
        recording = await backend._load_recording("access", "uuid", event)
    assert recording["recording_files"] == [A, B]
    sleep.assert_awaited_once()


@pytest.mark.asyncio
async def test_part_deleted_in_zoom_does_not_block_the_rest():
    event = {"recording_files": [A, B], "topic": "", "start_time": ""}
    with (
        patch.object(
            backend, "fetch_recording", AsyncMock(return_value={"recording_files": [A]})
        ),
        patch("asyncio.sleep", AsyncMock()) as sleep,
    ):
        recording = await backend._load_recording("access", "uuid", event)
    assert recording["recording_files"] == [A]
    assert sleep.await_count == 5


@pytest.mark.asyncio
async def test_waits_for_media_when_the_event_names_no_files():
    event = {"recording_files": [], "topic": "", "start_time": ""}
    answers = [{"recording_files": [VTT_FILE]}, {"recording_files": [A]}]
    with (
        patch.object(backend, "fetch_recording", AsyncMock(side_effect=answers)),
        patch("asyncio.sleep", AsyncMock()),
    ):
        recording = await backend._load_recording("access", "uuid", event)
    assert recording["recording_files"] == [A]


@pytest.mark.parametrize("first", [None, {"recording_files": [A]}])
@pytest.mark.asyncio
async def test_hanging_zoom_api_ends_the_wait(monkeypatch, first):
    monkeypatch.setattr(backend, "METADATA_SECONDS", 0.05)
    answers = [first] if first else []

    async def fetch(*_):
        if answers:
            return answers.pop()
        await asyncio.Event().wait()

    sleep = asyncio.sleep
    event = {"recording_files": [A, B], "topic": "", "start_time": ""}
    with (
        patch.object(backend, "fetch_recording", fetch),
        patch("asyncio.sleep", lambda _: sleep(0)),
    ):
        async with asyncio.timeout(5):
            recording = await backend._load_recording("access", "uuid", event)
    assert (recording and recording["recording_files"]) == (first and [A])
