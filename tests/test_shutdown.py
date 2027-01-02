import asyncio
import os
import signal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram import Bot, CallbackQuery, Update, User
from telegram.ext import Application, CallbackQueryHandler

from telegram_bot import bot as bot_module


def _press(data):
    return Update(
        1, callback_query=CallbackQuery("1", User(2, "u", False), "x", data=data)
    )


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
@pytest.mark.asyncio
async def test_stop_signal_finishes_running_and_queued_files(sig, capsys):
    """`docker stop` and a new release send SIGTERM while files may be in progress."""
    events = []
    started = asyncio.Event()

    async def get_me(self, **_):
        self._bot_user = User(1, "bot", True, username="bot")
        return self._bot_user

    async def block_the_queue(update, context):
        started.set()
        await asyncio.sleep(0.2)

    async def process_file(update, context):
        await asyncio.sleep(0.2)
        events.append(update.callback_query.data)

    def add_handlers(app):
        app.add_handler(CallbackQueryHandler(process_file, "^file", block=False))
        app.add_handler(CallbackQueryHandler(block_the_queue))
        for data in ("file running", "slow", "file queued"):
            app.update_queue.put_nowait(_press(data))

    async def disconnect():
        events.append("disconnect")

    bot = bot_module.TelegramTranscriptionBot.__new__(
        bot_module.TelegramTranscriptionBot
    )
    bot.initialize = AsyncMock()
    bot.setup_handlers = add_handlers
    bot.cleanup = disconnect
    app = Application.builder().token("1:a").build()
    app.updater.start_polling = AsyncMock()
    builder = MagicMock()
    builder.token.return_value.build.return_value = app

    with (
        patch.object(Bot, "get_me", get_me),
        patch.object(Bot, "set_my_commands", AsyncMock()),
        patch.object(bot_module, "get_settings", MagicMock()),
        patch.object(bot_module.Application, "builder", return_value=builder),
    ):
        running = asyncio.create_task(bot.run())
        await asyncio.wait_for(started.wait(), 5)
        assert "Bot is running" in capsys.readouterr().out
        os.kill(os.getpid(), sig)
        await asyncio.wait_for(running, 5)

    assert events == ["file running", "file queued", "disconnect"]
