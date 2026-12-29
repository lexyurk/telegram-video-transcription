from telegram import Audio, Chat, Message

from telegram_bot.bot import SUPPORTED_EXTENSIONS, _incoming_media


def test_unnamed_mpeg_audio_is_supported():
    audio = Audio("file-id-1", "unique", 60, mime_type="audio/mpeg", file_size=10)
    message = Message(1, None, Chat(1, "private"), audio=audio)
    name = _incoming_media(message).file_name
    assert name[name.rindex(".") :] in SUPPORTED_EXTENSIONS
