import asyncio
import io
from functools import partial
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from loguru import logger

from zoom_backend import app as backend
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
        names = await backend._names_from_zoom_transcript(
            recording, {}, SEGMENTS, "access", "uuid"
        )
    return names, download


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
async def test_webhook_fills_missing_recording_metadata():
    webhook = {"recording_files": [], "topic": "Planning", "start_time": "2026-02-05"}
    fetched = {"recording_files": [VTT_FILE], "topic": "Planning"}
    with patch.object(backend, "fetch_recording", AsyncMock(return_value=fetched)):
        recording = await backend._load_recording("access", "uuid", webhook)
    assert recording == {**webhook, "recording_files": [VTT_FILE]}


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
async def test_empty_file_list_from_zoom_replaces_the_webhook_files():
    webhook = {"recording_files": [VTT_FILE], "topic": "", "start_time": ""}
    fetched = {"recording_files": []}
    with patch.object(backend, "fetch_recording", AsyncMock(return_value=fetched)):
        recording = await backend._load_recording("access", "uuid", webhook)
    assert recording["recording_files"] == []


@pytest.mark.asyncio
async def test_null_recording_metadata_is_an_error():
    with (
        _http(lambda request: httpx.Response(200, content=b"null")),
        pytest.raises(ValueError),
    ):
        await fetch_recording("access", "uuid")


@pytest.mark.parametrize("value", [1767348000, None, "", "soon"])
def test_unreadable_start_time_is_ignored(value):
    assert backend._parse_zoom_time(value) is None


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


@pytest.mark.asyncio
async def test_metadata_is_requested_again_when_the_event_has_no_media():
    webhook = {"recording_files": [VTT_FILE], "topic": "", "start_time": ""}
    audio = {"file_type": "M4A", "download_url": "https://zoom.us/rec"}
    fetch = AsyncMock(
        side_effect=[httpx.ConnectTimeout("slow"), {"recording_files": [audio]}]
    )
    with (
        patch.object(backend, "fetch_recording", fetch),
        patch("asyncio.sleep", AsyncMock()),
    ):
        recording = await backend._load_recording("access", "uuid", webhook)
    assert recording["recording_files"] == [audio]
