"""Uploads, buttons and settings, driven by real Telegram updates."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from telegram import Update
from telegram.error import TimedOut
from telegram.ext import Application
from telegram.request import BaseRequest

from telegram_bot import bot as bot_module
from zoom_backend.db import ensure_db, get_conn, get_speaker_labels

USER = {"id": 7, "is_bot": False, "first_name": "Ann"}
CHAT = {"id": 7, "type": "private"}
BOT = {"id": 1, "is_bot": True, "first_name": "Bot", "username": "test_bot"}


def upload(message_id=10):
    return {
        "message_id": message_id,
        "date": 1767348000,
        "chat": CHAT,
        "from": USER,
        "document": {
            "file_id": "f",
            "file_unique_id": "u",
            "file_name": "call.mp4",
            "file_size": 1048576,
        },
    }


class FakeTelegram(BaseRequest):
    """Answer Bot API calls and remember them."""

    def __init__(self):
        self.calls, self.errors, self.sent = [], {}, 100
        self.timeouts = []

    read_timeout = 5

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **_):
        name = url.rsplit("/", 1)[1]
        data = request_data.json_parameters if request_data else {}
        self.calls.append((name, data))
        for text in self.timeouts:
            if text in data.get("text", ""):
                raise TimedOut()
        if name in self.errors:
            body = {"ok": False, "description": self.errors[name]}
            return 400, json.dumps(body).encode()
        if name == "getMe":
            result = BOT
        elif name.startswith(("send", "edit")):
            self.sent += 1
            result = {"message_id": self.sent, "date": 0, "chat": CHAT, "from": BOT}
        else:
            result = True
        return 200, json.dumps({"ok": True, "result": result}).encode()

    def texts(self):
        return [data["text"] for _, data in self.calls if "text" in data]

    def named(self, name):
        return [data for call, data in self.calls if call == name]


class Harness:
    def __init__(self, bot, app, telegram, db):
        self.bot, self.app, self.telegram, self.db = bot, app, telegram, db
        self.updates = 0

    async def send(self, **update):
        self.updates += 1
        data = {"update_id": self.updates, **update}
        await self.app.process_update(Update.de_json(data, self.app.bot))

    async def command(self, text):
        entity = {"type": "bot_command", "offset": 0, "length": len(text)}
        message = {**upload(), "text": text, "entities": [entity]}
        del message["document"]
        await self.send(message=message)

    async def tap(self, data, message_id=50, file=None, message=None, user=USER):
        if message is None:
            message = {
                "message_id": message_id,
                "date": 1767348001,
                "chat": CHAT,
                "from": BOT,
                "text": "What do you need?",
            }
            if file:
                message["reply_to_message"] = file
        await self.send(
            callback_query={
                "id": str(self.updates),
                "from": user,
                "chat_instance": "c",
                "data": data,
                "message": message,
            }
        )

    async def finish(self):
        """Wait for the files that are processed in the background."""
        while tasks := [
            t for t in asyncio.all_tasks() if t is not asyncio.current_task()
        ]:
            await asyncio.wait_for(asyncio.gather(*tasks), 5)

    def speaker_labels(self):
        with get_conn(self.db) as conn:
            return get_speaker_labels(conn, USER["id"], True)


@pytest.fixture
async def harness(tmp_path):
    db = str(tmp_path / "db.sqlite3")
    ensure_db(db)
    settings = SimpleNamespace(
        zoom_db_path=db,
        temp_dir=str(tmp_path),
        enable_diarization=True,
        max_file_size_mb=2048,
    )
    services = (
        "TranscriptionService",
        "SummarizationService",
        "SpeakerIdentificationService",
        "QuestionAnsweringService",
        "MediaInfoService",
        "MTProtoDownloader",
    )
    with (
        patch.multiple(bot_module, **dict.fromkeys(services, AsyncMock)),
        patch.object(bot_module, "get_settings", lambda: settings),
        patch("telegram_bot.services.file_service.get_settings", lambda: settings),
        patch.object(bot_module, "analytics"),
    ):
        bot = bot_module.TelegramTranscriptionBot()

        async def download(*_):
            path = tmp_path / "media"
            path.write_bytes(b"media")
            return str(path)

        bot.mtproto_downloader.download_file_by_message.side_effect = download
        bot.transcription_service.transcribe_audio.side_effect = (
            lambda path, diarize: "Speaker 0: Hi" if diarize else "Hi"
        )
        namer = bot.speaker_identification_service.process_transcript_with_speaker_names
        namer.side_effect = lambda text: text.replace("Speaker 0", "Ann")
        bot.summarization_service.create_summary_with_action_points.return_value = "Sum"
        bot.media_info_service.get_media_info.return_value = {}
        telegram = FakeTelegram()
        app = (
            Application.builder()
            .token("1:x")
            .request(telegram)
            .get_updates_request(FakeTelegram())
            .build()
        )
        bot.setup_handlers(app)
        errors = []

        async def remember_error(_, context):
            errors.append(context.error)

        app.add_error_handler(remember_error)
        await app.initialize()
        telegram.calls.clear()
        yield Harness(bot, app, telegram, db)
        await app.shutdown()
        assert errors == []


def buttons(data):
    markup = data["reply_markup"]
    markup = json.loads(markup) if isinstance(markup, str) else markup
    return [
        button["callback_data"] for row in markup["inline_keyboard"] for button in row
    ]


async def test_upload_asks_what_to_make_and_starts_nothing(harness):
    await harness.send(message=upload())
    await harness.finish()
    [question] = harness.telegram.named("sendMessage")
    assert buttons(question) == ["file:transcript", "file:summary"]
    # The buttons find the file through this reply.
    assert '"message_id": 10' in json.dumps(json.loads(question["reply_parameters"]))
    harness.bot.mtproto_downloader.download_file_by_message.assert_not_awaited()


async def test_unsupported_file_gets_no_buttons(harness):
    file = upload()
    file["document"]["file_name"] = "notes.pdf"
    await harness.send(message=file)
    [answer] = harness.telegram.named("sendMessage")
    assert "Unsupported" in answer["text"] and "reply_markup" not in answer


@pytest.mark.parametrize("choice,summaries", [("transcript", 0), ("summary", 1)])
async def test_choice_decides_on_the_summary(harness, choice, summaries):
    await harness.tap(f"file:{choice}", file=upload())
    await harness.finish()
    download = harness.bot.mtproto_downloader.download_file_by_message
    assert download.await_args.args[:2] == (CHAT["id"], 10)
    assert len(harness.telegram.named("sendDocument")) == 1
    summarize = harness.bot.summarization_service.create_summary_with_action_points
    assert summarize.await_count == summaries
    assert len(harness.telegram.named("sendMessage")) == summaries
    assert any("summary" in t.lower() for t in harness.telegram.texts()) == bool(
        summaries
    )
    assert harness.telegram.texts()[-1].startswith("✅")


async def test_double_tap_starts_one_job(harness):
    for choice in ("transcript", "summary"):
        await harness.tap(f"file:{choice}", file=upload())
    await harness.finish()
    assert len(harness.telegram.named("sendDocument")) == 1
    assert len(harness.telegram.named("answerCallbackQuery")) == 2


async def test_files_wait_for_each_other_but_the_bot_keeps_answering(harness):
    release, running, most = asyncio.Event(), 0, 0

    async def transcribe(path, diarize):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await release.wait()
        running -= 1
        return "Hi"

    harness.bot.transcription_service.transcribe_audio.side_effect = transcribe
    first = harness.tap("file:transcript", message_id=50, file=upload(10))
    await asyncio.wait_for(first, 1)
    while not running:
        await asyncio.sleep(0)
    await harness.tap("file:transcript", message_id=51, file=upload(11))
    await asyncio.wait_for(harness.command("/settings"), 1)
    assert "Settings" in harness.telegram.named("sendMessage")[-1]["text"]
    await asyncio.sleep(0.01)
    assert any("Waiting for another file" in t for t in harness.telegram.texts())
    release.set()
    await harness.finish()
    assert most == 1
    assert len(harness.telegram.named("sendDocument")) == 2


async def test_failed_file_does_not_block_the_next_one(harness):
    transcribe = harness.bot.transcription_service.transcribe_audio
    transcribe.side_effect = [RuntimeError("down"), "Hi"]
    await harness.tap("file:transcript", message_id=50, file=upload(10))
    await harness.tap("file:transcript", message_id=51, file=upload(11))
    await harness.finish()
    assert any("Error processing" in t for t in harness.telegram.texts())
    assert len(harness.telegram.named("sendDocument")) == 1


async def test_late_tap_still_works(harness):
    # Telegram refuses to answer taps made while the bot was down.
    harness.telegram.errors["answerCallbackQuery"] = "Query is too old"
    await harness.tap("file:transcript", file=upload())
    await harness.finish()
    assert len(harness.telegram.named("sendDocument")) == 1


@pytest.mark.parametrize(
    "message", [None, {"message_id": 50, "date": 0, "chat": CHAT}], ids=["gone", "old"]
)
async def test_missing_file_asks_to_send_it_again(harness, message):
    await harness.tap("file:transcript", message=message)
    await harness.finish()
    assert "send it again" in harness.telegram.texts()[-1]


async def test_settings_turn_speaker_labels_off_and_on(harness):
    await harness.command("/settings")
    assert buttons(harness.telegram.named("sendMessage")[0]) == ["speaker_labels:off:7"]

    await harness.tap("speaker_labels:off:7")
    assert harness.speaker_labels() is False
    assert buttons(harness.telegram.named("editMessageText")[-1]) == [
        "speaker_labels:on:7"
    ]
    await harness.tap("file:transcript", file=upload())
    await harness.finish()
    transcribe = harness.bot.transcription_service.transcribe_audio
    assert transcribe.await_args.args[1] is False
    namer = (
        harness.bot.speaker_identification_service.process_transcript_with_speaker_names
    )
    namer.assert_not_awaited()

    await harness.tap("speaker_labels:on:7")
    assert harness.speaker_labels() is True
    await harness.tap("file:transcript", message_id=51, file=upload())
    await harness.finish()
    assert transcribe.await_args.args[1] is True
    namer.assert_awaited_once()


async def test_double_tap_in_settings_is_harmless(harness):
    harness.telegram.errors["editMessageText"] = "Message is not modified"
    await harness.tap("speaker_labels:off:7")
    await harness.tap("speaker_labels:off:7")
    assert harness.speaker_labels() is False


@pytest.mark.parametrize(
    "step", ["Identifying speakers", "Creating summary", "ready above"]
)
async def test_failed_status_update_does_not_lose_the_result(harness, step):
    harness.telegram.timeouts = [step]
    await harness.tap("file:summary", file=upload())
    await harness.finish()
    assert len(harness.telegram.named("sendDocument")) == 1
    assert any("Sum" in t for t in harness.telegram.texts())
    assert not any("Error processing" in t for t in harness.telegram.texts())


async def test_outcome_arrives_even_if_the_status_message_is_deleted(harness):
    harness.telegram.errors["editMessageText"] = "Message to edit not found"
    await harness.tap(
        "file:transcript", message={"message_id": 50, "date": 0, "chat": CHAT}
    )
    await harness.finish()
    assert "send it again" in harness.telegram.named("sendMessage")[-1]["text"]


async def test_settings_belong_to_the_person_who_opened_them(harness):
    await harness.tap("speaker_labels:off:7", user={**USER, "id": 8})
    assert harness.speaker_labels() is True
    assert not harness.telegram.named("editMessageText")
    [answer] = harness.telegram.named("answerCallbackQuery")
    assert "your own" in answer["text"]


async def test_results_stay_in_their_forum_topic(harness):
    topic = {"message_thread_id": 42, "is_topic_message": True}
    prompt = {
        "message_id": 50,
        "date": 1767348001,
        "chat": {"id": -100, "type": "supergroup", "title": "Team", "is_forum": True},
        "from": BOT,
        "reply_to_message": {**upload(), **topic},
        **topic,
    }
    await harness.tap("file:summary", message=prompt)
    await harness.finish()
    results = harness.telegram.named("sendDocument") + harness.telegram.named(
        "sendMessage"
    )
    assert [str(r["message_thread_id"]) for r in results] == ["42", "42"]


async def test_slow_answer_does_not_block_buttons(harness):
    release = asyncio.Event()

    async def answer(*_):
        await release.wait()
        return "Because"

    questions = harness.bot.question_answering_service
    questions.answer_question_about_transcript.side_effect = answer
    transcript = upload(9)
    transcript["document"]["file_name"] = "transcript_1.txt"
    question = {**upload(), "text": "Why?", "reply_to_message": transcript}
    del question["document"]
    with patch.object(bot_module, "_read_document", AsyncMock(return_value="Hi")):
        await asyncio.wait_for(harness.send(message=question), 1)
        await asyncio.wait_for(harness.tap("speaker_labels:off:7"), 1)
        assert harness.speaker_labels() is False
        release.set()
        await harness.finish()
    assert any("Because" in t for t in harness.telegram.texts())
