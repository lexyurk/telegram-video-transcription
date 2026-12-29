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
        return await TranscriptionService().transcribe_with_segments(str(media))


@pytest.mark.asyncio
async def test_first_sentence_at_zero_keeps_its_segment(tmp_path):
    transcript, segments = await _transcribe(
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
    assert [(s["start"], s["speaker"], s["text"]) for s in segments] == [
        (0.0, 0, "Hello."),
        (1.5, 1, "Hi."),
    ]


@pytest.mark.asyncio
async def test_incomplete_parts_do_not_lose_the_rest(tmp_path):
    transcript, segments = await _transcribe(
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
    assert [s["text"] for s in segments] == ["Hello."]


@pytest.mark.asyncio
async def test_untimed_word_is_left_out_of_segments(tmp_path):
    transcript, segments = await _transcribe(
        tmp_path,
        {
            "transcript": "yes please",
            "words": [
                {"word": "yes", "speaker": 0},
                {"word": "please", "speaker": 0, "start": 1.0, "end": 1.5},
            ],
        },
    )
    assert transcript == "yes please"
    assert [s["text"] for s in segments] == ["please"]


@pytest.mark.asyncio
async def test_words_become_segments_without_paragraphs(tmp_path):
    words = [("a", 0.0, 0), ("b", 0.3, 0), ("c", 2.0, 0), ("d", 2.3, 1)]
    transcript, segments = await _transcribe(
        tmp_path,
        {
            "transcript": "a b c d",
            "words": [
                {"word": w, "start": start, "end": start + 0.2, "speaker": speaker}
                for w, start, speaker in words
            ],
        },
    )
    assert transcript == "a b c d"
    assert [(s["speaker"], s["text"]) for s in segments] == [
        (0, "a b"),
        (0, "c"),
        (1, "d"),
    ]


@pytest.mark.asyncio
async def test_silence_is_not_a_failure(tmp_path):
    assert await _transcribe(tmp_path, {"transcript": ""}) == ("", [])


@pytest.mark.asyncio
async def test_speech_without_a_transcript_is_a_failure(tmp_path):
    words = [{"word": "lost", "speaker": 0, "start": 0.0, "end": 1.0}]
    result = await _transcribe(tmp_path, {"transcript": None, "words": words})
    assert result == (None, [])
