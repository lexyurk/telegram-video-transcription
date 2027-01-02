"""Each person's settings, kept in a small SQLite file."""

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

from telegram_bot.config import get_settings


@contextmanager
def _database() -> Iterator[sqlite3.Connection]:
    path = get_settings().settings_db_path
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        with conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS user_settings "
                "(telegram_user_id INTEGER PRIMARY KEY, speaker_labels INTEGER NOT NULL)"
            )
            yield conn
    finally:
        conn.close()


def set_speaker_labels(telegram_user_id: int, enabled: bool) -> None:
    with _database() as conn:
        conn.execute(
            "INSERT INTO user_settings(telegram_user_id, speaker_labels) VALUES(?, ?) "
            "ON CONFLICT(telegram_user_id) DO UPDATE SET speaker_labels=excluded.speaker_labels",
            (telegram_user_id, enabled),
        )


def wants_speaker_labels(telegram_user_id: int) -> bool:
    """Return this person's choice, or ENABLE_DIARIZATION if they never chose."""
    with _database() as conn:
        row = conn.execute(
            "SELECT speaker_labels FROM user_settings WHERE telegram_user_id = ?",
            (telegram_user_id,),
        ).fetchone()
    return bool(row[0]) if row else get_settings().enable_diarization
