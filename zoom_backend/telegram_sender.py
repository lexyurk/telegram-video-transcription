"""Send messages and files through the Telegram Bot API."""

import os

import httpx

from telegram_bot.config import get_settings
from telegram_bot.text import split_message

# Seconds without progress. Telegram can take a while to answer after a large upload.
UPLOAD_TIMEOUT = 300.0


async def _call(
    method: str, data: dict, file: tuple[str, str, str] | None = None
) -> None:
    """Call a Bot API method as Markdown, then as plain text if Telegram rejects it."""
    url = f"https://api.telegram.org/bot{get_settings().telegram_bot_token}/{method}"
    async with httpx.AsyncClient(timeout=UPLOAD_TIMEOUT if file else 30.0) as client:

        async def post(payload: dict) -> httpx.Response:
            if not file:
                return await client.post(url, data=payload)
            field, path, filename = file
            with open(path, "rb") as content:
                return await client.post(
                    url, data=payload, files={field: (filename, content)}
                )

        try:
            response = await post({**data, "parse_mode": "Markdown"})
            if response.status_code == 400:
                response = await post(data)
        except httpx.HTTPError as e:
            # The original traceback contains the URL, and so the bot token.
            raise RuntimeError(
                f"Telegram {method} failed: {type(e).__name__}"
            ) from None
        if not response.is_success:
            # raise_for_status() would put the URL, and so the bot token, in the error.
            raise RuntimeError(
                f"Telegram {method} failed with HTTP {response.status_code}"
            )


async def send_telegram_audio(chat_id: int, path: str, caption: str) -> None:
    await _call(
        "sendAudio",
        {"chat_id": chat_id, "caption": caption},
        ("audio", path, os.path.basename(path)),
    )


async def send_telegram_document(
    chat_id: int, path: str, caption: str, filename: str
) -> None:
    await _call(
        "sendDocument",
        {"chat_id": chat_id, "caption": caption},
        ("document", path, filename),
    )


async def send_message(chat_id: int, text: str) -> None:
    await _call("sendMessage", {"chat_id": chat_id, "text": text})


async def send_long_message(chat_id: int, text: str) -> None:
    for chunk in split_message(text):
        await send_message(chat_id, chunk)
