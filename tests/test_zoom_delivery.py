"""Zoom webhook to Telegram delivery, with fake Zoom and Telegram servers."""

import asyncio
import hashlib
import hmac
import json
import time
from functools import partial
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from telegram_bot.services.file_service import FileService
from zoom_backend.db import (
    ensure_db,
    get_conn,
    mark_delivered,
    save_connection,
    upsert_user,
)

BOT_TOKEN = "123:SECRET"
RECORDING = {
    "uuid": "meeting-uuid",
    "topic": "Planning",
    "start_time": "2026-02-05T10:00:00Z",
    "recording_files": [
        {"recording_type": "audio_only", "download_url": "https://zoom.us/rec/audio"},
        {
            "recording_type": "audio_transcript",
            "file_type": "TRANSCRIPT",
            "download_url": "https://zoom.us/rec/names.vtt",
        },
    ],
}
VTT = "WEBVTT\n\n1\n00:00:00.000 --> 00:00:05.000\nAlice: Hello there everyone\n"
SEGMENTS = [{"start": 0.0, "end": 5.0, "speaker": 0, "text": "Hello there everyone"}]


class Servers:
    """Record Telegram calls and fail the chosen methods."""

    def __init__(self):
        self.sent = []
        self.failing = set()
        self.audio_status = 200
        self.api_down = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.telegram.org":
            method = request.url.path.split("/")[-1]
            if method in self.failing:
                return httpx.Response(413)
            self.sent.append((method, request.read().decode(errors="replace")))
            return httpx.Response(200, json={"ok": True})
        if self.api_down and request.url.host == "api.zoom.us":
            raise httpx.ConnectTimeout("timed out", request=request)
        if request.url.path == "/rec/audio":
            return httpx.Response(self.audio_status, content=b"audio")
        if request.url.path == "/rec/names.vtt":
            return httpx.Response(200, text=VTT)
        if request.url.path.endswith("/recordings"):
            return httpx.Response(200, json=RECORDING)
        return httpx.Response(404)

    @property
    def methods(self):
        return [method for method, _ in self.sent]


@pytest.fixture
def servers():
    return Servers()


@pytest.fixture
def temp_dir(tmp_path):
    path = tmp_path / "temp"
    path.mkdir()
    return path


@pytest.fixture
def post_event(tmp_path, temp_dir, monkeypatch, servers):
    db_path = str(tmp_path / "zoom.sqlite3")
    for name, value in {
        "TELEGRAM_BOT_TOKEN": BOT_TOKEN,
        "TELEGRAM_API_ID": "1",
        "TELEGRAM_API_HASH": "hash",
        "DEEPGRAM_API_KEY": "key",
        "GOOGLE_API_KEY": "key",
        "ZOOM_WEBHOOK_SECRET": "secret",
        "ZOOM_DB_PATH": db_path,
        "TEMP_DIR": str(temp_dir),
        "TMPDIR": str(temp_dir),
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("tempfile.tempdir", str(temp_dir))
    ensure_db(db_path)
    with get_conn(db_path) as conn:
        user_id = upsert_user(conn, 111, 222)
        tokens = {"access_token": "at", "refresh_token": "rt", "expires_in": 3600}
        save_connection(conn, "host", user_id, tokens)

    from zoom_backend import app as backend

    client = TestClient(backend.app)

    def post(event: str) -> None:
        body = json.dumps(
            {"event": event, "payload": {"object": {**RECORDING, "host_id": "host"}}}
        )
        timestamp = str(int(time.time()))
        digest = hmac.new(
            b"secret", f"v0:{timestamp}:{body}".encode(), hashlib.sha256
        ).hexdigest()
        response = client.post(
            "/webhooks/zoom",
            content=body,
            headers={
                "x-zm-request-timestamp": timestamp,
                "x-zm-signature": f"v0={digest}",
            },
        )
        assert response.status_code == 200

    with (
        patch(
            "httpx.AsyncClient",
            partial(httpx.AsyncClient, transport=httpx.MockTransport(servers)),
        ),
        patch.object(
            backend.TranscriptionService,
            "transcribe_with_segments",
            AsyncMock(return_value=("Speaker 0: Hello there everyone", SEGMENTS)),
        ),
        patch.object(
            backend.SummarizationService,
            "create_summary_with_action_points",
            AsyncMock(return_value="The summary"),
        ),
    ):
        yield post


def test_both_zoom_events_deliver_one_transcript(post_event, servers, temp_dir):
    post_event("recording.completed")
    post_event("recording.transcript_completed")

    assert servers.methods == ["sendAudio", "sendDocument", "sendMessage"]
    document = servers.sent[1][1]
    assert "Alice: Hello there everyone" in document
    assert 'filename="transcript_' in document
    assert list(temp_dir.iterdir()) == []


def test_rejected_audio_still_delivers_transcript(post_event, servers):
    servers.failing = {"sendAudio"}
    post_event("recording.completed")

    assert servers.methods == ["sendDocument", "sendMessage"]
    assert "audio file could not be sent" in servers.sent[0][1]


def test_failure_after_delivery_does_not_send_the_transcript_again(post_event, servers):
    # The summary and the error message about it both fail.
    servers.failing = {"sendMessage"}
    with pytest.raises(RuntimeError):
        post_event("recording.completed")
    post_event("recording.transcript_completed")

    assert servers.methods.count("sendDocument") == 1


@pytest.mark.parametrize("first_delivers", [True, False])
@pytest.mark.asyncio
async def test_event_during_processing_takes_over_only_after_a_failure(
    post_event, first_delivers
):
    from zoom_backend import app as backend

    runs = []

    async def process(meeting_uuid):
        runs.append(meeting_uuid)
        await asyncio.sleep(0)
        if len(runs) > 1 or first_delivers:
            with get_conn(backend.get_settings().zoom_db_path) as conn:
                mark_delivered(conn, meeting_uuid)

    with patch.object(backend, "process_recording", process):
        await asyncio.gather(*(backend.deliver_recording("m") for _ in range(3)))
    assert len(runs) == (1 if first_delivers else 2)


def test_bridge_copy_is_deleted(post_event, servers, temp_dir, monkeypatch):
    monkeypatch.setattr("zoom_backend.app.get_bridge_chat_id", lambda *_: 999)
    post_event("recording.completed")
    assert servers.methods.count("sendDocument") == 2
    assert list(temp_dir.iterdir()) == []


def test_unreachable_zoom_api_falls_back_to_the_event(post_event, servers):
    servers.api_down = True
    with patch("asyncio.sleep", AsyncMock()):
        post_event("recording.completed")
    assert "sendDocument" in servers.methods


def test_failed_delivery_hides_token_and_is_retried(post_event, servers, temp_dir):
    servers.failing = {"sendDocument"}
    post_event("recording.completed")
    assert not any("SECRET" in body for _, body in servers.sent)
    assert "sendDocument" not in servers.methods
    assert list(temp_dir.iterdir()) == []

    servers.failing = set()
    post_event("recording.transcript_completed")
    assert "sendDocument" in servers.methods


def test_failed_download_tells_the_user(post_event, servers):
    servers.audio_status = 500
    post_event("recording.completed")
    assert servers.methods == ["sendMessage"]


@pytest.mark.asyncio
async def test_same_file_name_keeps_transcripts_apart(temp_dir):
    with patch("telegram_bot.services.file_service.get_settings") as settings:
        settings.return_value.temp_dir = str(temp_dir)
        first = await FileService.create_text_file("first", "transcript.txt")
        second = await FileService.create_text_file("second", "transcript.txt")
    with open(first) as a, open(second) as b:
        assert (a.read(), b.read()) == ("first", "second")


def test_subtitles_are_never_sent_as_audio(post_event, servers):
    subtitles = [RECORDING["recording_files"][1]]
    with patch.dict(RECORDING, recording_files=subtitles):
        post_event("recording.transcript_completed")
    assert servers.sent == []

    post_event("recording.completed")
    assert servers.methods == ["sendAudio", "sendDocument", "sendMessage"]
