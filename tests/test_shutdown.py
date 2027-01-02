import asyncio
import os
import signal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from telegram_bot import bot as bot_module


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
@pytest.mark.asyncio
async def test_stop_signal_finishes_work_before_closing(sig):
    """`docker stop` and a new release send SIGTERM while files may be in progress."""
    calls = []
    app = MagicMock()
    app.initialize = AsyncMock()
    app.start = AsyncMock()
    app.bot.set_my_commands = AsyncMock()
    app.updater.running = True
    polling = asyncio.Event()

    async def start_polling(**_):
        polling.set()

    def record(name):
        async def call():
            calls.append(name)

        return call

    app.updater.start_polling = start_polling
    app.updater.stop = record("stop receiving")
    app.stop = record("finish work")
    app.shutdown = record("close")
    builder = MagicMock()
    builder.token.return_value.build.return_value = app

    bot = bot_module.TelegramTranscriptionBot.__new__(
        bot_module.TelegramTranscriptionBot
    )
    bot.initialize = AsyncMock()
    bot.setup_handlers = MagicMock()
    bot.cleanup = record("disconnect")

    with (
        patch.object(bot_module, "get_settings", MagicMock()),
        patch.object(bot_module.Application, "builder", return_value=builder),
    ):
        running = asyncio.create_task(bot.run())
        await asyncio.wait_for(polling.wait(), 5)
        await asyncio.sleep(0.05)
        assert not running.done()
        os.kill(os.getpid(), sig)
        await asyncio.wait_for(running, 5)

    assert calls == ["stop receiving", "finish work", "close", "disconnect"]
