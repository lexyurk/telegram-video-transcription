import json
import os
import sqlite3
from contextlib import contextmanager
from typing import Any


def ensure_db(path: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with sqlite3.connect(path) as conn:
        # The bot and the Zoom backend start together. Let one finish first.
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_user_id INTEGER,
                chat_id INTEGER,
                locale TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS zoom_connections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                zoom_user_id TEXT UNIQUE,
                access_token TEXT,
                refresh_token TEXT,
                expires_at INTEGER,
                email TEXT,
                FOREIGN KEY(user_id) REFERENCES users(id)
            )
            """
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS delivered_meetings (zoom_meeting_uuid TEXT PRIMARY KEY)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_settings (
                telegram_user_id INTEGER PRIMARY KEY,
                speaker_labels INTEGER NOT NULL
            )
            """
        )
        # Migration: add bridge_chat_id column to zoom_connections if missing
        _migrate_add_bridge_chat_id(conn)


def _migrate_add_bridge_chat_id(conn: sqlite3.Connection) -> None:
    """Add bridge_chat_id column to zoom_connections if it doesn't exist."""
    cur = conn.execute("PRAGMA table_info(zoom_connections)")
    columns = {row[1] for row in cur.fetchall()}
    if "bridge_chat_id" not in columns:
        conn.execute("ALTER TABLE zoom_connections ADD COLUMN bridge_chat_id INTEGER")


@contextmanager
def get_conn(path: str):
    conn = sqlite3.connect(path)
    try:
        conn.row_factory = sqlite3.Row
        yield conn
        conn.commit()
    finally:
        conn.close()


def upsert_user(conn: sqlite3.Connection, telegram_user_id: int, chat_id: int) -> int:
    cur = conn.execute(
        "SELECT id FROM users WHERE telegram_user_id = ? AND chat_id = ?",
        (telegram_user_id, chat_id),
    )
    row = cur.fetchone()
    if row:
        return int(row[0])
    cur = conn.execute(
        "INSERT INTO users(telegram_user_id, chat_id) VALUES(?, ?)",
        (telegram_user_id, chat_id),
    )
    return int(cur.lastrowid)


def save_connection(
    conn: sqlite3.Connection,
    zoom_user_id: str,
    user_id: int,
    tokens: dict[str, Any],
    email: str | None = None,
) -> None:
    expires_in = int(tokens.get("expires_in", 3600))
    from time import time

    expires_at = int(time()) + expires_in - 60
    conn.execute(
        """
        INSERT INTO zoom_connections(zoom_user_id, user_id, access_token, refresh_token, expires_at, email)
        VALUES(?, ?, ?, ?, ?, ?)
        ON CONFLICT(zoom_user_id) DO UPDATE SET
          user_id=excluded.user_id,
          access_token=excluded.access_token,
          refresh_token=excluded.refresh_token,
          expires_at=excluded.expires_at,
          email=excluded.email
        """,
        (
            zoom_user_id,
            user_id,
            tokens.get("access_token"),
            tokens.get("refresh_token"),
            expires_at,
            email,
        ),
    )


def get_connection_by_zoom_user_id(
    conn: sqlite3.Connection, zoom_user_id: str
) -> sqlite3.Row | None:
    cur = conn.execute(
        "SELECT * FROM zoom_connections WHERE zoom_user_id = ?",
        (zoom_user_id,),
    )
    return cur.fetchone()


def get_chat_id_for_zoom_user(
    conn: sqlite3.Connection, zoom_user_id: str
) -> int | None:
    cur = conn.execute(
        """
        SELECT users.chat_id FROM zoom_connections
        JOIN users ON users.id = zoom_connections.user_id
        WHERE zoom_connections.zoom_user_id = ?
        """,
        (zoom_user_id,),
    )
    row = cur.fetchone()
    return int(row[0]) if row else None


def get_telegram_user_id_for_zoom_user(
    conn: sqlite3.Connection, zoom_user_id: str
) -> int | None:
    """Get the telegram_user_id associated with a zoom_user_id."""
    cur = conn.execute(
        """
        SELECT users.telegram_user_id FROM zoom_connections
        JOIN users ON users.id = zoom_connections.user_id
        WHERE zoom_connections.zoom_user_id = ?
        """,
        (zoom_user_id,),
    )
    row = cur.fetchone()
    return int(row[0]) if row else None


def delete_connection(conn: sqlite3.Connection, zoom_user_id: str) -> None:
    conn.execute("DELETE FROM zoom_connections WHERE zoom_user_id = ?", (zoom_user_id,))


def mark_delivered(conn: sqlite3.Connection, zoom_meeting_uuid: str) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO delivered_meetings(zoom_meeting_uuid) VALUES(?)",
        (zoom_meeting_uuid,),
    )


def is_delivered(conn: sqlite3.Connection, zoom_meeting_uuid: str) -> bool:
    cur = conn.execute(
        "SELECT 1 FROM delivered_meetings WHERE zoom_meeting_uuid = ?",
        (zoom_meeting_uuid,),
    )
    return cur.fetchone() is not None


def _audio_prefix(zoom_meeting_uuid: str) -> str:
    # Meeting UUIDs have no spaces, so this never starts the key of a whole meeting.
    return f"{zoom_meeting_uuid} audio "


def mark_audio_sent(
    conn: sqlite3.Connection, zoom_meeting_uuid: str, file: dict[str, Any]
) -> None:
    """Remember a sent audio file, so that a retry does not send it again."""
    identity = {k: file.get(k) for k in ("id", "recording_start", "recording_end")}
    mark_delivered(conn, _audio_prefix(zoom_meeting_uuid) + json.dumps(identity))


def get_sent_audio(
    conn: sqlite3.Connection, zoom_meeting_uuid: str
) -> list[dict[str, Any]]:
    """Return the ID, start and end of each audio file sent for a meeting."""
    prefix = _audio_prefix(zoom_meeting_uuid)
    rows = conn.execute(
        "SELECT substr(zoom_meeting_uuid, length(?1) + 1) FROM delivered_meetings "
        "WHERE substr(zoom_meeting_uuid, 1, length(?1)) = ?1",
        (prefix,),
    )
    return [json.loads(row[0]) for row in rows]


def get_connection_by_telegram_user_id(
    conn: sqlite3.Connection, telegram_user_id: int
) -> sqlite3.Row | None:
    """Get zoom connection by Telegram user across chats."""
    cur = conn.execute(
        """
        SELECT zc.* FROM zoom_connections zc
        JOIN users u ON u.id = zc.user_id
        WHERE u.telegram_user_id = ?
        ORDER BY zc.id DESC
        LIMIT 1
        """,
        (telegram_user_id,),
    )
    return cur.fetchone()


def update_tokens_by_zoom_user_id(
    conn: sqlite3.Connection, zoom_user_id: str, tokens: dict[str, Any]
) -> None:
    from time import time

    expires_in = int(tokens.get("expires_in", 3600))
    expires_at = int(time()) + expires_in - 60
    conn.execute(
        """
        UPDATE zoom_connections
        SET access_token = ?, refresh_token = ?, expires_at = ?
        WHERE zoom_user_id = ?
        """,
        (
            tokens.get("access_token"),
            tokens.get("refresh_token"),
            expires_at,
            zoom_user_id,
        ),
    )


def set_speaker_labels(
    conn: sqlite3.Connection, telegram_user_id: int, enabled: bool
) -> None:
    conn.execute(
        """
        INSERT INTO user_settings(telegram_user_id, speaker_labels) VALUES(?, ?)
        ON CONFLICT(telegram_user_id) DO UPDATE SET speaker_labels=excluded.speaker_labels
        """,
        (telegram_user_id, enabled),
    )


def get_speaker_labels(
    conn: sqlite3.Connection, telegram_user_id: int | None, default: bool
) -> bool:
    """Tell if this person wants speaker labels; `default` if they never chose."""
    row = conn.execute(
        "SELECT speaker_labels FROM user_settings WHERE telegram_user_id = ?",
        (telegram_user_id,),
    ).fetchone()
    return bool(row[0]) if row else default


# --- Bridge functions ---


def set_bridge_chat_id(
    conn: sqlite3.Connection, zoom_user_id: str, bridge_chat_id: int | None
) -> None:
    """Set or clear bridge_chat_id for a zoom connection."""
    conn.execute(
        "UPDATE zoom_connections SET bridge_chat_id = ? WHERE zoom_user_id = ?",
        (bridge_chat_id, zoom_user_id),
    )


def get_bridge_chat_id(conn: sqlite3.Connection, zoom_user_id: str) -> int | None:
    """Get bridge_chat_id for a zoom connection. Returns None if not set."""
    cur = conn.execute(
        "SELECT bridge_chat_id FROM zoom_connections WHERE zoom_user_id = ?",
        (zoom_user_id,),
    )
    row = cur.fetchone()
    if row and row[0] is not None:
        return int(row[0])
    return None
