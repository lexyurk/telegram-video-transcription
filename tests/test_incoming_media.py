import pytest
from telegram import Audio, Chat, Message

from telegram_bot.bot import _incoming_media


@pytest.mark.parametrize(
    "mime_type,extension",
    [
        ("audio/mpeg", ".mp3"),
        ("audio/x-m4a", ".mp3"),
        ("audio/wav", ".wav"),
        (None, ".mp3"),
    ],
)
def test_unnamed_audio_gets_a_supported_name(mime_type, extension):
    audio = Audio("file-id-1", "unique", 60, mime_type=mime_type, file_size=10)
    message = Message(1, None, Chat(1, "private"), audio=audio)
    assert _incoming_media(message).file_name == f"audio_file-id-{extension}"
