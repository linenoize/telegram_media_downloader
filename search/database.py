"""SQLite FTS5 database for message indexing."""

import sqlite3
import logging
from typing import List, Optional
from dataclasses import dataclass

logger = logging.getLogger("search.database")


@dataclass
class IndexedMessage:
    """Represents a message stored in the search index."""
    message_id: int
    channel_id: int
    channel_title: str
    text: str
    filename: str
    media_type: str
    date: str
    sender_name: str


class SearchDatabase:
    """Manages the SQLite FTS5 search index."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self.conn: Optional[sqlite3.Connection] = None

    def initialize(self):
        """Create database tables if they don't exist."""
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")

        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                message_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                channel_title TEXT NOT NULL DEFAULT '',
                text TEXT NOT NULL DEFAULT '',
                filename TEXT NOT NULL DEFAULT '',
                media_type TEXT NOT NULL DEFAULT 'text',
                date TEXT NOT NULL DEFAULT '',
                sender_name TEXT NOT NULL DEFAULT '',
                UNIQUE(channel_id, message_id)
            )
        """)

        self.conn.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                text, filename, channel_title,
                content='messages',
                content_rowid='id',
                tokenize='porter unicode61 remove_diacritics 2'
            )
        """)

        self.conn.executescript("""
            CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
                INSERT INTO messages_fts(rowid, text, filename, channel_title)
                VALUES (new.id, new.text, new.filename, new.channel_title);
            END;

            CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
                INSERT INTO messages_fts(messages_fts, rowid, text, filename, channel_title)
                VALUES ('delete', old.id, old.text, old.filename, old.channel_title);
            END;

            CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
                INSERT INTO messages_fts(messages_fts, rowid, text, filename, channel_title)
                VALUES ('delete', old.id, old.text, old.filename, old.channel_title);
                INSERT INTO messages_fts(rowid, text, filename, channel_title)
                VALUES (new.id, new.text, new.filename, new.channel_title);
            END;
        """)

        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS sync_state (
                channel_id INTEGER PRIMARY KEY,
                channel_title TEXT NOT NULL DEFAULT '',
                last_synced_message_id INTEGER NOT NULL DEFAULT 0,
                total_indexed INTEGER NOT NULL DEFAULT 0,
                last_sync_time TEXT NOT NULL DEFAULT ''
            )
        """)

        self.conn.commit()
        logger.info("Search database initialized at %s", self.db_path)

    def insert_message(self, msg: IndexedMessage) -> bool:
        """Insert or ignore a message into the index. Returns True if inserted."""
        try:
            cursor = self.conn.execute(
                """INSERT OR IGNORE INTO messages
                   (message_id, channel_id, channel_title, text, filename,
                    media_type, date, sender_name)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (msg.message_id, msg.channel_id, msg.channel_title,
                 msg.text, msg.filename, msg.media_type, msg.date, msg.sender_name)
            )
            self.conn.commit()
            return cursor.rowcount > 0
        except sqlite3.IntegrityError:
            return False

    def insert_messages_batch(self, messages: List[IndexedMessage]):
        """Batch insert messages for efficiency during sync."""
        self.conn.executemany(
            """INSERT OR IGNORE INTO messages
               (message_id, channel_id, channel_title, text, filename,
                media_type, date, sender_name)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            [(m.message_id, m.channel_id, m.channel_title, m.text,
              m.filename, m.media_type, m.date, m.sender_name) for m in messages]
        )
        self.conn.commit()

    def fts_search(self, query: str, limit: int = 200) -> List[dict]:
        """Run FTS5 prefix search to get candidate messages.

        Returns list of dicts with all message fields plus BM25 rank score.
        Uses prefix matching (query*) to broaden results for fuzzy re-ranking.
        """
        tokens = query.strip().split()
        fts_query = " OR ".join(f'"{t}"*' for t in tokens if t)
        if not fts_query:
            return []

        cursor = self.conn.execute(
            """SELECT m.message_id, m.channel_id, m.channel_title, m.text,
                      m.filename, m.media_type, m.date, m.sender_name,
                      rank
               FROM messages_fts
               JOIN messages m ON m.id = messages_fts.rowid
               WHERE messages_fts MATCH ?
               ORDER BY rank
               LIMIT ?""",
            (fts_query, limit)
        )
        columns = [desc[0] for desc in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]

    def fts_search_expanded(self, tokens: set, limit: int = 500) -> List[dict]:
        """Run FTS5 prefix search with a pre-built token set.

        Used for cross-language search where tokens come from multiple
        language variants of the query.
        """
        fts_query = " OR ".join(f'"{t}"*' for t in tokens if t)
        if not fts_query:
            return []

        cursor = self.conn.execute(
            """SELECT m.message_id, m.channel_id, m.channel_title, m.text,
                      m.filename, m.media_type, m.date, m.sender_name,
                      rank
               FROM messages_fts
               JOIN messages m ON m.id = messages_fts.rowid
               WHERE messages_fts MATCH ?
               ORDER BY rank
               LIMIT ?""",
            (fts_query, limit)
        )
        columns = [desc[0] for desc in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]

    def get_all_texts_for_fuzzy(self, limit: int = 50000) -> List[dict]:
        """Get recent messages for pure fuzzy matching fallback.

        Used when FTS5 returns too few results.
        """
        cursor = self.conn.execute(
            """SELECT message_id, channel_id, channel_title, text,
                      filename, media_type, date, sender_name
               FROM messages
               ORDER BY id DESC
               LIMIT ?""",
            (limit,)
        )
        columns = [desc[0] for desc in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]

    def get_sync_state(self, channel_id: int) -> int:
        """Get the last synced message ID for a channel."""
        cursor = self.conn.execute(
            "SELECT last_synced_message_id FROM sync_state WHERE channel_id = ?",
            (channel_id,)
        )
        row = cursor.fetchone()
        return row[0] if row else 0

    def update_sync_state(self, channel_id: int, channel_title: str,
                          last_msg_id: int, total_indexed: int):
        """Update sync state for a channel."""
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            """INSERT INTO sync_state (channel_id, channel_title, last_synced_message_id,
                                       total_indexed, last_sync_time)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(channel_id) DO UPDATE SET
                   channel_title = excluded.channel_title,
                   last_synced_message_id = excluded.last_synced_message_id,
                   total_indexed = excluded.total_indexed,
                   last_sync_time = excluded.last_sync_time""",
            (channel_id, channel_title, last_msg_id, total_indexed, now)
        )
        self.conn.commit()

    def get_total_indexed(self) -> int:
        """Get total number of indexed messages."""
        cursor = self.conn.execute("SELECT COUNT(*) FROM messages")
        return cursor.fetchone()[0]

    def close(self):
        """Close the database connection."""
        if self.conn:
            self.conn.close()
