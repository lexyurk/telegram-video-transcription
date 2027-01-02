from unittest.mock import MagicMock, patch

import pytest

from telegram_bot.services.transcription_service import TranscriptionService


def _sentence(text, start, end):
    return {"text": text, "start": start, "end": end}


async def _transcribe(tmp_path, alternative):
    media = tmp_path / "audio.mp3"
    media.write_bytes(b"audio")
    response = {"results": {"channels": [{"alternatives": [alternative]}]}}
    with (
        patch(
            "telegram_bot.services.transcription_service.get_settings",
            return_value=MagicMock(deepgram_timeout_seconds=300),
        ),
        patch.object(
            TranscriptionService, "_transcribe_file_stream", return_value=response
        ),
    ):
        return await TranscriptionService().transcribe_audio(str(media))


@pytest.mark.asyncio
async def test_paragraphs_get_speaker_labels(tmp_path):
    transcript = await _transcribe(
        tmp_path,
        {
            "transcript": "Hello. Hi.",
            "paragraphs": {
                "paragraphs": [
                    {"speaker": 0, "sentences": [_sentence("Hello.", 0.0, 1.0)]},
                    {"speaker": 1, "sentences": [_sentence("Hi.", 1.5, 2.0)]},
                ]
            },
        },
    )
    assert transcript == "Speaker 0: Hello.\n\nSpeaker 1: Hi."


@pytest.mark.asyncio
async def test_incomplete_paragraphs_do_not_lose_the_rest(tmp_path):
    transcript = await _transcribe(
        tmp_path,
        {
            "transcript": "Hello. Bye.",
            "paragraphs": {
                "paragraphs": [
                    {
                        "speaker": 0,
                        "sentences": [
                            _sentence("Hello.", 0.0, 1.0),
                            _sentence("Bye.", None, None),
                            {"start": 2.0, "end": 3.0},
                        ],
                    },
                    {"speaker": 1, "sentences": None},
                    {"speaker": 1},
                ]
            },
        },
    )
    assert transcript == "Speaker 0: Hello. Bye."


@pytest.mark.parametrize(
    "alternative",
    [
        {"transcript": ""},
        {"transcript": None, "words": [{"word": "lost", "start": 0.0, "end": 1.0}]},
    ],
)
@pytest.mark.asyncio
async def test_no_text_gives_no_transcript(tmp_path, alternative):
    assert await _transcribe(tmp_path, alternative) is None
