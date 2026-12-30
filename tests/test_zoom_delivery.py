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
    set_speaker_labels,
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
        self.files = {"/rec/names.vtt": VTT}
        self.participants = []
        self.early_recordings = []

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
        if request.url.path in self.files:
            return httpx.Response(200, text=self.files[request.url.path])
        if request.url.path.endswith("/recordings") and self.early_recordings:
            return httpx.Response(200, json=self.early_recordings.pop(0))
        if request.url.path.endswith("/recordings"):
            return httpx.Response(200, json=RECORDING)
        if request.url.path.endswith("/participants"):
            return httpx.Response(200, json={"participants": self.participants})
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


def test_speaker_labels_can_be_turned_off(two_parts, post_event, servers, monkeypatch):
    from zoom_backend import app as backend

    monkeypatch.setattr("zoom_backend.app.get_bridge_chat_id", lambda *_: 999)
    servers.participants = [{"name": "Alice"}, {"name": "Bob"}]
    asked = []
    # Zoom has no transcripts yet.
    servers.files = {"/rec/first": "first", "/rec/second": "second"}

    async def transcribe(path, diarize):
        asked.append(diarize)
        with open(path) as audio:
            texts = {"first": "Speaker 1: is a title", "second": "Speaker 2: too"}
            return texts[audio.read()], []

    with get_conn(backend.get_settings().zoom_db_path) as conn:
        set_speaker_labels(conn, 111, False)
    with patch.object(
        backend.TranscriptionService, "transcribe_with_segments", side_effect=transcribe
    ):
        post_event("recording.completed")
    assert asked == [False, False]
    documents = [body for method, body in servers.sent if method == "sendDocument"]
    assert len(documents) == 2
    assert all(
        "\n\nSpeaker 1: is a title\n\nSpeaker 2: too\r\n" in body for body in documents
    )
    # They only serve to name speakers, so nothing waits for them.
    servers.sleep.assert_not_awaited()
    # The copy for the bridge chat still says who took part.
    assert any("Alice" in body and "Bob" in body for _, body in servers.sent)


def test_bridge_copy_is_deleted(post_event, servers, temp_dir, monkeypatch):
    monkeypatch.setattr("zoom_backend.app.get_bridge_chat_id", lambda *_: 999)
    post_event("recording.completed")
    assert servers.methods.count("sendDocument") == 2
    assert list(temp_dir.iterdir()) == []


def test_unreachable_zoom_api_is_reported_and_retried(post_event, servers):
    servers.api_down = True
    with patch("asyncio.sleep", AsyncMock()):
        post_event("recording.completed")
    assert servers.methods == ["sendMessage"]
    assert "Could+not+get+the+recording" in servers.sent[0][1]

    servers.api_down = False
    post_event("recording.transcript_completed")
    assert servers.methods.count("sendDocument") == 1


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
    with (
        patch.dict(RECORDING, recording_files=subtitles),
        patch("asyncio.sleep", AsyncMock()),
    ):
        post_event("recording.transcript_completed")
    assert servers.sent == []

    post_event("recording.completed")
    assert servers.methods == ["sendAudio", "sendDocument", "sendMessage"]


def _part(name, start, end):
    """Zoom's audio and transcript files of one part."""
    times = {"recording_start": f"{DAY}{start}Z", "recording_end": f"{DAY}{end}Z"}
    url = f"https://zoom.us/rec/{name}"
    return [
        {"id": name, "recording_type": "audio_only", "download_url": url, **times},
        {"file_type": "TRANSCRIPT", "download_url": f"{url}.vtt", **times},
    ]


DAY = "2026-02-05T"
PARTS = _part("second", "10:15:00", "10:25:00") + _part("first", "10:00:00", "10:10:00")


@pytest.fixture
def two_parts(post_event, servers):
    """A recording that was stopped and restarted, with the later part listed first."""
    from zoom_backend import app as backend

    results = {
        "first": ("Speaker 0: Morning\n\nSpeaker 1: Hi", _segments(0, 1)),
        "second": ("Speaker 0: Back again\n\nSpeaker 1: Yes", _segments(0, 1)),
    }
    servers.files = {
        "/rec/first": "first",
        "/rec/second": "second",
        "/rec/first.vtt": _vtt("Alice", "Bob"),
        "/rec/second.vtt": _vtt("Bob", "Alice"),
    }

    async def transcribe(path, diarize):
        with open(path) as audio:
            return results[audio.read()]

    with (
        patch.dict(RECORDING, recording_files=PARTS),
        patch.object(
            backend.TranscriptionService,
            "transcribe_with_segments",
            side_effect=transcribe,
        ),
        patch("asyncio.sleep", AsyncMock()) as sleep,
    ):
        servers.sleep = sleep
        yield results


def _segments(*speakers):
    return [
        {"start": 5.0 * i, "end": 5.0 * i + 5, "speaker": speaker, "text": "x"}
        for i, speaker in enumerate(speakers)
    ]


def _vtt(*names):
    cues = [
        f"00:00:{5 * i:02}.000 --> 00:00:{5 * i + 5:02}.000\n{name}: x\n"
        for i, name in enumerate(names)
    ]
    return "\n".join(["WEBVTT\n", *cues])


def _document(servers):
    [body] = [body for method, body in servers.sent if method == "sendDocument"]
    text = body.split("Recording Date: February 05, 2026 at 10:00\n\n")[1]
    return text.split("\r\n--")[0]


def test_restarted_recording_gives_one_transcript(
    two_parts, post_event, servers, temp_dir
):
    post_event("recording.completed")
    post_event("recording.transcript_completed")

    assert servers.methods == ["sendAudio", "sendAudio", "sendDocument", "sendMessage"]
    for number, name in enumerate(["first", "second"], 1):
        audio = servers.sent[number - 1][1]
        assert f"Part {number} of 2" in audio
        assert f"\r\n\r\n{name}\r\n" in audio
    assert _document(servers) == (
        "Alice: Morning\n\nBob: Hi\n\nBob: Back again\n\nAlice: Yes"
    )
    servers.sleep.assert_not_awaited()
    assert list(temp_dir.iterdir()) == []


def test_unnamed_speakers_of_two_parts_are_not_mixed_up(two_parts, post_event, servers):
    servers.files = {"/rec/first": "first", "/rec/second": "second"}
    post_event("recording.completed")
    assert _document(servers) == (
        "Speaker 0: Morning\n\nSpeaker 1: Hi\n\nSpeaker 2: Back again\n\nSpeaker 3: Yes"
    )
    # Both parts wait for Zoom's transcripts together: 5 pauses, not 10.
    assert servers.sleep.await_count == 5


def test_participants_do_not_name_speakers_of_a_restarted_recording(
    two_parts, post_event, servers
):
    del servers.files["/rec/first.vtt"], servers.files["/rec/second.vtt"]
    servers.participants = [{"name": "Alice"}, {"name": "Bob"}, {"name": "Carol"}]
    post_event("recording.completed")
    assert _document(servers).startswith("Speaker 0: Morning\n\nSpeaker 1: Hi")


def test_participants_name_speakers_of_one_part(two_parts, post_event, servers):
    servers.participants = [{"name": "Alice"}, {"name": "Bob"}]
    audio = _part("first", "10:00:00", "10:10:00")[:1]
    with patch.dict(RECORDING, recording_files=audio):
        post_event("recording.completed")
    assert _document(servers) == "Alice: Morning\n\nBob: Hi"


def test_download_token_outlives_a_slow_download(two_parts, post_event, servers):
    now, reply = 0.0, servers.__class__.__call__

    def zoom(self, request):
        nonlocal now
        path = request.url.path
        if path.endswith("/recordings"):
            expires = now + int(request.url.params.get("ttl", 0))
            token = {"download_access_token": f"until {expires}"}
            return httpx.Response(200, json={**RECORDING, **token})
        if path in ("/rec/first", "/rec/second"):
            token = request.headers.get("authorization", "").split()[-1]
            if float(token or 0) < now:
                return httpx.Response(401)
            now += 300
        return reply(self, request)

    with patch.object(Servers, "__call__", zoom):
        post_event("recording.completed")
    assert "Alice: Yes" in _document(servers)


@pytest.mark.parametrize("ready", ["first", "second"])
def test_one_missing_zoom_transcript_does_not_name_the_other_part(
    two_parts, post_event, servers, ready
):
    other = {"first": "second", "second": "first"}[ready]
    del servers.files[f"/rec/{other}.vtt"]
    post_event("recording.completed")
    named = {
        "first": "Alice: Morning\n\nBob: Hi\n\nSpeaker 2: Back again\n\nSpeaker 3: Yes",
        "second": "Speaker 0: Morning\n\nSpeaker 1: Hi\n\nBob: Back again\n\nAlice: Yes",
    }
    assert _document(servers) == named[ready]


def test_failed_part_sends_no_transcript_until_a_retry(two_parts, post_event, servers):
    working, two_parts["second"] = two_parts["second"], (None, [])
    post_event("recording.completed")
    assert "sendDocument" not in servers.methods
    assert "Could+not+create+transcript" in servers.sent[-1][1]

    two_parts["second"] = working
    post_event("recording.transcript_completed")
    assert "Alice: Yes" in _document(servers)
    # The audio of both parts arrived the first time.
    assert servers.methods.count("sendAudio") == 2


def test_failed_part_download_sends_nothing(two_parts, post_event, servers):
    del servers.files["/rec/second"]
    post_event("recording.completed")
    assert servers.methods == ["sendMessage"]


@pytest.mark.parametrize("silent", ["first", "second"])
def test_silent_part_does_not_block_the_other(two_parts, post_event, servers, silent):
    two_parts[silent] = ("", [])
    post_event("recording.completed")
    spoken = {
        "first": "Bob: Back again\n\nAlice: Yes",
        "second": "Alice: Morning\n\nBob: Hi",
    }
    assert _document(servers) == spoken[silent]


def test_silent_part_without_zoom_transcript_causes_no_wait(
    two_parts, post_event, servers
):
    two_parts["second"] = ("", [])
    del servers.files["/rec/second.vtt"]
    post_event("recording.completed")
    servers.sleep.assert_not_awaited()


def test_one_zoom_transcript_can_name_both_parts(two_parts, post_event, servers):
    audio = [file for file in PARTS if "file_type" not in file]
    whole = _part("whole", "10:00:00", "10:25:00")[1]
    # The second part starts 15 minutes after the first.
    second = _vtt("Bob", "Alice").removeprefix("WEBVTT\n").replace("00:00:", "00:15:")
    servers.files["/rec/whole.vtt"] = _vtt("Alice", "Bob") + second
    with patch.dict(RECORDING, recording_files=[*audio, whole]):
        post_event("recording.completed")
    assert _document(servers) == (
        "Alice: Morning\n\nBob: Hi\n\nBob: Back again\n\nAlice: Yes"
    )


def test_unsent_audio_parts_are_named(two_parts, post_event, servers):
    servers.failing = {"sendAudio"}
    post_event("recording.completed")
    assert "audio file (part 1, 2) could not be sent" in servers.sent[0][1]


def test_retry_sends_only_the_audio_that_did_not_arrive(two_parts, post_event, servers):
    working, two_parts["second"] = two_parts["second"], (None, [])
    servers.failing = {"sendAudio"}
    post_event("recording.completed")
    servers.failing = set()
    post_event("recording.transcript_completed")
    two_parts["second"] = working
    post_event("recording.transcript_completed")
    assert servers.methods.count("sendAudio") == 2
    assert "could not be sent" not in servers.sent[-2][1]


def test_two_people_with_one_name_are_not_matched_across_parts(
    two_parts, post_event, servers
):
    servers.files["/rec/first.vtt"] = _vtt("Sam", "Sam")
    servers.files["/rec/second.vtt"] = _vtt("Sam", "Alice")
    post_event("recording.completed")
    assert _document(servers) == (
        "Sam (1): Morning\n\nSam (2): Hi\n\nSam (3): Back again\n\nAlice: Yes"
    )


def test_shared_zoom_transcript_does_not_name_a_part_from_its_neighbour(
    two_parts, post_event, servers
):
    audio = [
        *_part("first", "10:00:00", "10:10:00")[:1],
        *_part("second", "10:10:05", "10:20:00")[:1],
    ]
    whole = _part("whole", "10:00:00", "10:20:00")[1]
    late = _vtt("Alice", "Bob").replace("00:00:", "00:09:").replace("09:0", "09:5")
    servers.files["/rec/whole.vtt"] = late
    with patch.dict(RECORDING, recording_files=[*audio, whole]):
        post_event("recording.completed")
    assert "Speaker 2: Back again\n\nSpeaker 3: Yes" in _document(servers)


@pytest.mark.parametrize("retry_id", ["first", "first in another format"])
def test_retry_of_one_part_does_not_send_its_audio_again(
    two_parts, post_event, servers, retry_id
):
    audio, transcript = _part("first", "10:00:00", "10:10:00")
    servers.failing = {"sendDocument"}
    with patch.dict(RECORDING, recording_files=[audio, transcript]):
        post_event("recording.completed")
        servers.failing = set()
        RECORDING["recording_files"] = [{**audio, "id": retry_id}, transcript]
        post_event("recording.transcript_completed")
    assert servers.methods.count("sendAudio") == 1
    assert _document(servers) == "Alice: Morning\n\nBob: Hi"


def test_event_that_names_one_part_delivers_all(two_parts, post_event, servers):
    latest = [file for file in PARTS if "second" in file["download_url"]]
    # The API lists nothing at first, then every part.
    servers.early_recordings = [
        {**RECORDING, "recording_files": files} for files in ([], PARTS)
    ]
    with patch.dict(RECORDING, recording_files=latest):
        post_event("recording.completed")
    assert _document(servers) == (
        "Alice: Morning\n\nBob: Hi\n\nBob: Back again\n\nAlice: Yes"
    )


@pytest.mark.parametrize(
    "start, end",
    [
        ("10:00:00Z", "10:10:00Z"),
        ("10:00:01Z", "10:10:01Z"),
        ("10:00:00+00:00", "10:10:00+00:00"),
    ],
)
def test_retry_in_another_format_does_not_send_the_audio_again(
    two_parts, post_event, servers, start, end
):
    audio, transcript = _part("first", "10:00:00", "10:10:00")
    video = {
        "id": "video",
        "file_type": "MP4",
        "recording_type": "active_speaker",
        "recording_start": DAY + start,
        "recording_end": DAY + end,
        "download_url": "https://zoom.us/rec/video",
    }
    servers.files["/rec/video"] = "first"
    servers.failing = {"sendDocument"}
    with patch.dict(RECORDING, recording_files=[audio, video, transcript]):
        post_event("recording.completed")
        servers.failing = set()
        # The host deleted the audio file since.
        RECORDING["recording_files"] = [video, transcript]
        post_event("recording.transcript_completed")
    assert servers.methods.count("sendAudio") == 1
    assert _document(servers) == "Alice: Morning\n\nBob: Hi"


def test_retry_without_start_times_does_not_send_the_audio_again(post_event, servers):
    [audio, transcript] = RECORDING["recording_files"]
    servers.failing = {"sendDocument"}
    with patch.dict(RECORDING, recording_files=[{**audio, "id": "a"}, transcript]):
        post_event("recording.completed")
        servers.failing = set()
        post_event("recording.transcript_completed")
    assert servers.methods == [
        "sendAudio",
        "sendMessage",
        "sendDocument",
        "sendMessage",
    ]


def test_part_published_during_processing_is_included(two_parts, post_event, servers):
    async def publish(_):
        RECORDING["recording_files"] = PARTS

    servers.sleep.side_effect = publish
    # The list is behind once more when processing starts again.
    only_first = [file for file in PARTS if file.get("id") == "first"]
    servers.early_recordings = [
        {**RECORDING, "recording_files": files} for files in (only_first, PARTS, [])
    ]
    with patch.dict(RECORDING, recording_files=only_first):
        post_event("recording.completed")
    assert _document(servers) == (
        "Alice: Morning\n\nBob: Hi\n\nBob: Back again\n\nAlice: Yes"
    )
    assert servers.methods.count("sendAudio") == 2


@pytest.mark.asyncio
async def test_part_named_by_an_event_during_processing_is_included(
    two_parts, post_event, servers
):
    from zoom_backend import app as backend

    first = [file for file in PARTS if "first" in file["download_url"]]
    second = [file for file in PARTS if "second" in file["download_url"]]
    service = backend.TranscriptionService
    transcribe = service.transcribe_with_segments.side_effect
    queued = []

    async def publish_second_part(path, diarize):
        if not queued:
            RECORDING["recording_files"] = PARTS
            event = backend.deliver_recording("m", "host", 222, second)
            queued.append(asyncio.create_task(event))
            await asyncio.sleep(0)
        return await transcribe(path, diarize)

    with (
        patch.dict(RECORDING, recording_files=first),
        patch.object(
            service, "transcribe_with_segments", side_effect=publish_second_part
        ),
    ):
        await backend.deliver_recording("m", "host", 222, first)
        await queued[0]
    assert _document(servers) == (
        "Alice: Morning\n\nBob: Hi\n\nBob: Back again\n\nAlice: Yes"
    )
    assert servers.methods.count("sendAudio") == 2


def test_unanswered_last_check_still_delivers(two_parts, post_event, servers):
    from zoom_backend import app as backend

    answers = [RECORDING]

    async def fetch(*_):
        if answers:
            return answers.pop()
        raise httpx.ConnectTimeout("slow")

    with patch.object(backend, "fetch_recording", fetch):
        post_event("recording.completed")
    assert "Alice: Yes" in _document(servers)
    assert servers.sleep.await_count == 5


def test_last_check_survives_a_failed_request(two_parts, post_event, servers):
    from zoom_backend import app as backend

    first = [file for file in PARTS if "first" in file["download_url"]]
    failed = httpx.ConnectTimeout("slow")
    listed = [first, failed, PARTS, PARTS, PARTS]
    answers = [
        files if files is failed else {**RECORDING, "recording_files": files}
        for files in listed
    ]
    with (
        patch.dict(RECORDING, recording_files=first),
        patch.object(backend, "fetch_recording", AsyncMock(side_effect=answers)),
    ):
        post_event("recording.completed")
    assert _document(servers) == (
        "Alice: Morning\n\nBob: Hi\n\nBob: Back again\n\nAlice: Yes"
    )
    assert servers.methods.count("sendAudio") == 2


def test_known_part_is_not_dropped_when_zoom_stops_answering(
    two_parts, post_event, servers
):
    from zoom_backend import app as backend

    only_first = [file for file in PARTS if file.get("id") == "first"]
    # The second answer comes while waiting for names, and adds a part.
    answers = [{**RECORDING, "recording_files": f} for f in (only_first, PARTS)]

    async def fetch(*_):
        if answers:
            return answers.pop(0)
        raise httpx.ConnectTimeout("slow")

    with (
        patch.dict(RECORDING, recording_files=only_first),
        patch.object(backend, "fetch_recording", fetch),
    ):
        post_event("recording.completed")
    assert "sendDocument" not in servers.methods

    post_event("recording.transcript_completed")
    assert "Alice: Yes" in _document(servers)
    assert servers.methods.count("sendAudio") == 2
