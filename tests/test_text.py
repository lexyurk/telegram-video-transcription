import pytest

from telegram_bot.text import split_message


@pytest.mark.parametrize(
    "message",
    ["word " * 30, "x" * 95, "short\n" + "word " * 30 + "\nend", "line\n" * 30],
)
def test_no_part_is_too_long_and_no_text_is_lost(message):
    parts = split_message(message, 40)
    assert all(0 < len(part) <= 40 for part in parts)
    assert "".join("".join(parts).split()) == "".join(message.split())
