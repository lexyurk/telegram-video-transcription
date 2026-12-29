from functools import partial
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from zoom_backend import app as backend
from zoom_backend.telegram_sender import send_message
from zoom_backend.vtt import match_speaker_names
from zoom_backend.zoom_client import download_audio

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


@pytest.mark.asyncio
async def test_telegram_errors_do_not_contain_the_bot_token():
    with (
        _http(lambda request: httpx.Response(429)),
        patch(
            "zoom_backend.telegram_sender.get_settings",
            return_value=MagicMock(telegram_bot_token="123:SECRET"),
        ),
        pytest.raises(RuntimeError) as error,
    ):
        await send_message(1, "hi")
    assert "SECRET" not in str(error.value)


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
