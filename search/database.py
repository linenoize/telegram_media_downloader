"""SQLite FTS5 database for message indexing."""

import sqlite3
import logging
import threading
import time
from typing import Iterable, List, Optional, Tuple
from dataclasses import dataclass, field
from urllib.parse import urlsplit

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
    links: List[str] = field(default_factory=list)


def _link_host(url: str) -> str:
    """Host of a URL in lower case, without www."""
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def _fts_prefix_query(tokens: Iterable[str]) -> str:
    """Match any of the words, as prefixes. Quotes are doubled so they stay literal."""
    quoted = (t.replace('"', '""') for t in tokens if t)
    return " OR ".join(f'"{t}"*' for t in quoted)


class SearchDatabase:
    """Manages the SQLite FTS5 search index."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self.conn: Optional[sqlite3.Connection] = None
        # The one connection is shared across threads (check_same_thread=False):
        # the pyrogram loop thread writes via the real-time indexer while the
        # Flask thread reads/prunes for the cleanup dashboard. This lock makes
        # each write method's transaction atomic so a commit on one thread can
        # never flush another thread's half-finished transaction.
        self._lock = threading.RLock()

    def initialize(self):
        """Create database tables if they don't exist."""
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        # Wait (instead of immediately raising "database is locked") when another
        # connection -- e.g. the dedup worker's own connection -- holds the WAL
        # writer. 15s comfortably covers the indexer's short writes.
        self.conn.execute("PRAGMA busy_timeout=15000")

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

        # Id ranges (gap_low, gap_high) that still have to be read. A sync opens a gap
        # up to the newest message and shrinks it from the top, so it can stop at any
        # point and continue later.
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS sync_gaps (
                channel_id INTEGER NOT NULL,
                gap_low INTEGER NOT NULL,
                gap_high INTEGER NOT NULL,
                PRIMARY KEY (channel_id, gap_low)
            )
        """)

        # Every link of a message, including links hidden behind words and buttons
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS message_links (
                channel_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                url TEXT NOT NULL,
                host TEXT NOT NULL,
                PRIMARY KEY (channel_id, message_id, url)
            ) WITHOUT ROWID
        """)
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_message_links_host ON message_links(host)"
        )

        self._init_cleanup_schema()

        self.conn.commit()
        logger.info("Search database initialized at %s", self.db_path)

    def _init_cleanup_schema(self):
        """Additive schema for the channel-cleanup / dedup dashboard.

        Message content hashes live in a SEPARATE ``message_hash`` table (not as
        columns on ``messages``) on purpose: ``messages`` has AFTER UPDATE FTS
        triggers, so writing a hash onto every existing row would fire millions
        of FTS rebuilds on the 1.7GB index. A side table sidesteps that entirely.
        """
        # Per-message content hashes (norm_hash = exact normalized text hash,
        # simhash = 64-bit SimHash for near-duplicate detection). channel_id is
        # denormalized so overlap can be computed without joining back.
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS message_hash (
                id INTEGER PRIMARY KEY,
                channel_id INTEGER NOT NULL,
                norm_hash TEXT,
                simhash INTEGER
            )
        """)
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_message_hash_norm "
            "ON message_hash(norm_hash) WHERE norm_hash IS NOT NULL"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_message_hash_channel "
            "ON message_hash(channel_id)"
        )

        # Pairwise channel content overlap (channel_a < channel_b).
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS channel_overlap (
                channel_a INTEGER NOT NULL,
                channel_b INTEGER NOT NULL,
                shared_exact INTEGER NOT NULL DEFAULT 0,
                shared_near INTEGER NOT NULL DEFAULT 0,
                count_a INTEGER NOT NULL DEFAULT 0,
                count_b INTEGER NOT NULL DEFAULT 0,
                overlap_a_in_b REAL NOT NULL DEFAULT 0,
                overlap_b_in_a REAL NOT NULL DEFAULT 0,
                jaccard REAL NOT NULL DEFAULT 0,
                computed_at TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (channel_a, channel_b)
            )
        """)

        # Enriched per-channel metadata for the dashboard (membership, liveness,
        # activity, storage). Populated by search/channel_audit.py.
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS channel_meta (
                channel_id INTEGER PRIMARY KEY,
                title TEXT NOT NULL DEFAULT '',
                username TEXT NOT NULL DEFAULT '',
                chat_type TEXT NOT NULL DEFAULT '',
                member_count INTEGER NOT NULL DEFAULT 0,
                unread_count INTEGER NOT NULL DEFAULT 0,
                is_member INTEGER NOT NULL DEFAULT 1,
                is_dead INTEGER NOT NULL DEFAULT 0,
                dead_reason TEXT NOT NULL DEFAULT '',
                archived INTEGER NOT NULL DEFAULT 0,
                muted INTEGER NOT NULL DEFAULT 0,
                message_count INTEGER NOT NULL DEFAULT 0,
                last_message_date TEXT NOT NULL DEFAULT '',
                last_probed TEXT NOT NULL DEFAULT ''
            )
        """)

    def insert_message(self, msg: IndexedMessage) -> bool:
        """Insert or ignore a message into the index. Returns True if inserted.

        Tolerant of a transient ``database is locked`` (a long prune/rebuild on
        another connection): retries briefly, then skips rather than letting the
        exception bubble into the pyrogram message dispatcher. Skipped messages
        are picked up by the next full sync (the insert is idempotent).
        """
        for attempt in range(3):
            try:
                with self._lock:
                    cursor = self.conn.execute(
                        """INSERT OR IGNORE INTO messages
                           (message_id, channel_id, channel_title, text, filename,
                            media_type, date, sender_name)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        (msg.message_id, msg.channel_id, msg.channel_title,
                         msg.text, msg.filename, msg.media_type, msg.date,
                         msg.sender_name)
                    )
                    self._insert_links([msg])
                    self.conn.commit()
                    return cursor.rowcount > 0
            except sqlite3.IntegrityError:
                return False
            except sqlite3.OperationalError as exc:
                if "locked" in str(exc).lower() and attempt < 2:
                    time.sleep(0.2 * (attempt + 1))
                    continue
                logger.warning(
                    "insert_message skipped (db busy) for channel %s msg %s: %s",
                    msg.channel_id, msg.message_id, exc,
                )
                return False
        return False

    def insert_messages_batch(self, messages: List[IndexedMessage]):
        """Batch insert messages for efficiency during sync."""
        with self._lock:
            self.conn.executemany(
                """INSERT OR IGNORE INTO messages
                   (message_id, channel_id, channel_title, text, filename,
                    media_type, date, sender_name)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                [(m.message_id, m.channel_id, m.channel_title, m.text,
                  m.filename, m.media_type, m.date, m.sender_name) for m in messages]
            )
            self._insert_links(messages)
            self.conn.commit()

    def _insert_links(self, messages: List[IndexedMessage]):
        """Store the links of messages. The caller holds the lock and commits."""
        self.conn.executemany(
            "INSERT OR IGNORE INTO message_links VALUES (?, ?, ?, ?)",
            [(m.channel_id, m.message_id, url, _link_host(url))
             for m in messages for url in m.links],
        )

    def find_link_messages(self, hosts: Tuple[str, ...],
                           channel_id: Optional[int] = None) -> List[dict]:
        """Messages that link to one of the hosts; ``urls`` holds their stored links.

        Messages indexed before links were stored are found by their text.
        """
        marks = ", ".join("?" for _ in hosts)
        phrases = " OR ".join('"' + host.replace(".", " ") + '"' for host in hosts)
        fields = ("m.message_id, m.channel_id, m.channel_title, m.text, "
                  "m.filename, m.date")
        # Links first: the planner must not walk all messages
        query = f"""SELECT {fields}, group_concat(l.url, ' ') AS urls
                    FROM message_links l
                    CROSS JOIN messages m ON m.channel_id = l.channel_id
                                         AND m.message_id = l.message_id
                    WHERE l.host IN ({marks})
                      AND (?1x IS NULL OR m.channel_id = ?1x)
                    GROUP BY m.id
                    UNION ALL
                    SELECT {fields}, '' AS urls
                    FROM messages_fts JOIN messages m ON m.id = messages_fts.rowid
                    WHERE messages_fts MATCH ?
                      AND (?1x IS NULL OR m.channel_id = ?1x)""".replace("?1x", "?")
        # Its own connection: this runs in a worker thread beside the indexer
        conn = sqlite3.connect(self.db_path, timeout=15)
        try:
            cursor = conn.execute(
                query,
                (*hosts, channel_id, channel_id, phrases, channel_id, channel_id),
            )
            columns = [desc[0] for desc in cursor.description]
            return [dict(zip(columns, row)) for row in cursor.fetchall()]
        finally:
            conn.close()

    def fts_search(self, query: str, limit: int = 200) -> List[dict]:
        """Run FTS5 prefix search to get candidate messages.

        Returns list of dicts with all message fields plus BM25 rank score.
        Uses prefix matching (query*) to broaden results for fuzzy re-ranking.
        """
        fts_query = _fts_prefix_query(query.split())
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
        fts_query = _fts_prefix_query(tokens)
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

    def start_sync(self, channel_id: int, channel_title: str, newest_id: int):
        """Note that messages up to newest_id exist and still have to be read"""
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        last_id = self.get_sync_state(channel_id)
        with self._lock:
            if newest_id > last_id:
                self.conn.execute(
                    "INSERT OR REPLACE INTO sync_gaps VALUES (?, ?, ?)",
                    (channel_id, last_id, newest_id + 1),
                )
            self.conn.execute(
                """INSERT INTO sync_state (channel_id, channel_title,
                                           last_synced_message_id, last_sync_time)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(channel_id) DO UPDATE SET
                       channel_title = excluded.channel_title,
                       last_synced_message_id = excluded.last_synced_message_id,
                       last_sync_time = excluded.last_sync_time""",
                (channel_id, channel_title, max(newest_id, last_id), now)
            )
            self.conn.commit()

    def get_sync_gaps(self, channel_id: int) -> List[Tuple[int, int]]:
        """Unread id ranges of a channel, newest first. Both ends are exclusive."""
        return self.conn.execute(
            "SELECT gap_low, gap_high FROM sync_gaps WHERE channel_id = ? "
            "ORDER BY gap_high DESC",
            (channel_id,)
        ).fetchall()

    def shrink_sync_gap(self, channel_id: int, gap_low: int, gap_high: int):
        """Everything from gap_high up is read. A gap with nothing left is removed."""
        with self._lock:
            if gap_high <= gap_low + 1:
                self.conn.execute(
                    "DELETE FROM sync_gaps WHERE channel_id = ? AND gap_low = ?",
                    (channel_id, gap_low)
                )
            else:
                self.conn.execute(
                    "UPDATE sync_gaps SET gap_high = ? "
                    "WHERE channel_id = ? AND gap_low = ?",
                    (gap_high, channel_id, gap_low)
                )
            self.conn.commit()

    def request_full_sync(self):
        """Read every known channel again from the top at the next sync"""
        with self._lock:
            self.conn.execute("DELETE FROM sync_gaps")
            self.conn.execute(
                "INSERT INTO sync_gaps "
                "SELECT channel_id, 0, last_synced_message_id + 1 FROM sync_state "
                "WHERE last_synced_message_id > 0"
            )
            self.conn.commit()

    def get_total_indexed(self) -> int:
        """Get total number of indexed messages."""
        cursor = self.conn.execute("SELECT COUNT(*) FROM messages")
        return cursor.fetchone()[0]

    # ------------------------------------------------------------------
    # Channel-cleanup / dedup helpers
    # ------------------------------------------------------------------

    def get_indexed_channel_ids(self) -> List[int]:
        """Return distinct channel ids that have indexed messages."""
        cursor = self.conn.execute(
            "SELECT DISTINCT channel_id FROM messages"
        )
        return [row[0] for row in cursor.fetchall()]

    def count_unhashed(self, conn: Optional[sqlite3.Connection] = None) -> int:
        """Count messages that do not yet have a content hash."""
        c = conn or self.conn
        cursor = c.execute(
            "SELECT COUNT(*) FROM messages m "
            "WHERE NOT EXISTS (SELECT 1 FROM message_hash h WHERE h.id = m.id)"
        )
        return cursor.fetchone()[0]

    def get_channel_stats(self) -> dict:
        """Per-channel message_count and last_message_date (MAX date)."""
        cursor = self.conn.execute(
            "SELECT channel_id, COUNT(*), MAX(date), "
            "       MAX(channel_title) "
            "FROM messages GROUP BY channel_id"
        )
        stats = {}
        for cid, count, last_date, title in cursor.fetchall():
            stats[cid] = {
                "message_count": count,
                "last_message_date": last_date or "",
                "title": title or "",
            }
        return stats

    def replace_overlap(self, rows: List[tuple]):
        """Replace the entire channel_overlap table.

        Each row: (channel_a, channel_b, shared_exact, shared_near,
                   count_a, count_b, overlap_a_in_b, overlap_b_in_a,
                   jaccard, computed_at).
        """
        with self._lock:
            self.conn.execute("DELETE FROM channel_overlap")
            self.conn.executemany(
                """INSERT OR REPLACE INTO channel_overlap
                   (channel_a, channel_b, shared_exact, shared_near, count_a,
                    count_b, overlap_a_in_b, overlap_b_in_a, jaccard, computed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                rows,
            )
            self.conn.commit()

    def get_overlap_pairs(self, min_shared: int = 5,
                          limit: int = 500) -> List[dict]:
        """Return channel pairs ordered by shared content, with titles."""
        cursor = self.conn.execute(
            """SELECT o.channel_a, o.channel_b, o.shared_exact, o.shared_near,
                      o.count_a, o.count_b, o.overlap_a_in_b, o.overlap_b_in_a,
                      o.jaccard, o.computed_at,
                      ma.title AS title_a, mb.title AS title_b
               FROM channel_overlap o
               LEFT JOIN channel_meta ma ON ma.channel_id = o.channel_a
               LEFT JOIN channel_meta mb ON mb.channel_id = o.channel_b
               WHERE o.shared_exact >= ?
               ORDER BY o.shared_exact DESC
               LIMIT ?""",
            (min_shared, limit),
        )
        columns = [d[0] for d in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]

    def get_subset_suggestions(self, min_overlap: float = 0.8,
                               min_shared: int = 10,
                               limit: int = 500) -> List[dict]:
        """Channels whose content is largely contained in another channel.

        Returns directional rows: ``subset`` is the channel that can likely be
        left, ``superset`` is the one that already carries its content.
        ``contained`` is the fraction of the subset present in the superset.
        """
        cursor = self.conn.execute(
            """SELECT channel_a, channel_b, shared_exact, count_a, count_b,
                      overlap_a_in_b, overlap_b_in_a,
                      ma.title AS title_a, mb.title AS title_b
               FROM channel_overlap o
               LEFT JOIN channel_meta ma ON ma.channel_id = o.channel_a
               LEFT JOIN channel_meta mb ON mb.channel_id = o.channel_b
               WHERE o.shared_exact >= ?
                 AND (o.overlap_a_in_b >= ? OR o.overlap_b_in_a >= ?)""",
            (min_shared, min_overlap, min_overlap),
        )
        columns = [d[0] for d in cursor.description]
        rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
        out = []
        for r in rows:
            # Orient each pair so the more-contained channel is the "subset".
            if r["overlap_a_in_b"] >= r["overlap_b_in_a"]:
                out.append({
                    "subset_id": r["channel_a"], "subset_title": r["title_a"],
                    "superset_id": r["channel_b"], "superset_title": r["title_b"],
                    "contained": r["overlap_a_in_b"],
                    "shared": r["shared_exact"],
                    "subset_count": r["count_a"], "superset_count": r["count_b"],
                })
            else:
                out.append({
                    "subset_id": r["channel_b"], "subset_title": r["title_b"],
                    "superset_id": r["channel_a"], "superset_title": r["title_a"],
                    "contained": r["overlap_b_in_a"],
                    "shared": r["shared_exact"],
                    "subset_count": r["count_b"], "superset_count": r["count_a"],
                })
        out.sort(key=lambda x: (x["contained"], x["shared"]), reverse=True)
        return out[:limit]

    def get_coverage_groups(self, min_overlap: float = 0.8,
                            min_shared: int = 5,
                            limit: int = 200) -> dict:
        """Group redundant channels under a "keeper" you can keep instead.

        Builds a directed containment graph from ``channel_overlap``: an edge
        ``child -> parent`` means ``min_overlap`` (or more) of ``child``'s
        content is already present in ``parent``. The *roots* of that graph
        (channels not contained in anything) become **keepers**; everything
        reachable beneath a keeper is a channel you could leave and still keep
        its content via the keeper.

        Returns ``{"groups": [...], "threshold": min_overlap}`` where each group
        is::

            {
              "keeper_id", "keeper_title", "keeper_count",
              "covered": [ {channel_id, title, count, contained, shared,
                            parent_id, parent_title, depth,
                            share_of_keeper?}, ... ],   # DFS order, depth>=1
              "covered_count", "direct_count", "total_shared"
            }

        ``contained`` is the fraction of that channel held by its *direct
        parent* (the edge traversed); ``share_of_keeper`` (direct children only)
        is the fraction of the keeper mirrored by that child
        (``shared / keeper_count``) — the "70% of this group is also in B"
        signal for the composition bar.
        """
        cursor = self.conn.execute(
            """SELECT o.channel_a, o.channel_b, o.shared_exact,
                      o.count_a, o.count_b, o.overlap_a_in_b, o.overlap_b_in_a,
                      ma.title AS title_a, mb.title AS title_b
               FROM channel_overlap o
               LEFT JOIN channel_meta ma ON ma.channel_id = o.channel_a
               LEFT JOIN channel_meta mb ON mb.channel_id = o.channel_b
               WHERE o.shared_exact >= ?""",
            (min_shared,),
        )
        columns = [d[0] for d in cursor.description]
        pairs = [dict(zip(columns, row)) for row in cursor.fetchall()]

        # Diagnostics so the UI can explain an empty result: how many overlapping
        # pairs exist at this min_shared, and the strongest containment found
        # (the best directional overlap across all pairs). If max_containment is
        # below min_overlap, the threshold -- not "no duplicates" -- is why the
        # grouped view is empty.
        pair_count = len(pairs)
        max_containment = 0.0
        for p in pairs:
            m = max(p["overlap_a_in_b"] or 0.0, p["overlap_b_in_a"] or 0.0)
            if m > max_containment:
                max_containment = m

        title: dict = {}
        count: dict = {}
        covers: dict = {}        # parent -> list of (child, contained_frac, shared)
        contained_in: dict = {}  # child  -> set of parents

        def _reg(cid, t, c):
            if cid not in title or (not title.get(cid) and t):
                title[cid] = t or title.get(cid) or str(cid)
            if c is not None:
                count[cid] = max(count.get(cid, 0), c or 0)

        for p in pairs:
            a, b = p["channel_a"], p["channel_b"]
            _reg(a, p["title_a"], p["count_a"])
            _reg(b, p["title_b"], p["count_b"])
            a_in_b = p["overlap_a_in_b"] or 0.0
            b_in_a = p["overlap_b_in_a"] or 0.0
            shared = p["shared_exact"] or 0
            ca, cb = p["count_a"] or 0, p["count_b"] or 0

            edges = []  # (child, parent, contained_fraction_of_child_in_parent)
            if a_in_b >= min_overlap:
                edges.append((a, b, a_in_b))
            if b_in_a >= min_overlap:
                edges.append((b, a, b_in_a))
            # Mutual containment (near-identical channels) -> keep one direction:
            # the smaller channel is the child of the larger (ties: higher id).
            if len(edges) == 2:
                if ca < cb or (ca == cb and a > b):
                    edges = [(a, b, a_in_b)]
                else:
                    edges = [(b, a, b_in_a)]

            for child, parent, frac in edges:
                covers.setdefault(parent, []).append((child, frac, shared))
                contained_in.setdefault(child, set()).add(parent)

        # Keepers = channels that cover something but are themselves contained
        # in nothing (roots of the containment DAG).
        roots = [k for k in covers if k not in contained_in]

        groups = []
        for root in roots:
            nodes: list = []
            visited = {root}

            def _walk(parent, depth):
                children = sorted(
                    covers.get(parent, []), key=lambda x: x[2], reverse=True
                )
                for child, frac, shared in children:
                    if child in visited:
                        continue
                    visited.add(child)
                    nodes.append({
                        "channel_id": child,
                        "title": title.get(child, str(child)),
                        "count": count.get(child, 0),
                        "contained": frac,
                        "shared": shared,
                        "parent_id": parent,
                        "parent_title": title.get(parent, str(parent)),
                        "depth": depth,
                    })
                    _walk(child, depth + 1)

            _walk(root, 1)
            if not nodes:
                continue

            keeper_count = count.get(root, 0) or 0
            direct = [n for n in nodes if n["depth"] == 1]
            for n in direct:
                n["share_of_keeper"] = (
                    (n["shared"] / keeper_count) if keeper_count else 0.0
                )
            groups.append({
                "keeper_id": root,
                "keeper_title": title.get(root, str(root)),
                "keeper_count": keeper_count,
                "covered": nodes,
                "covered_count": len(nodes),
                "direct_count": len(direct),
                "total_shared": sum(n["shared"] for n in direct),
            })

        groups.sort(
            key=lambda g: (g["covered_count"], g["total_shared"]), reverse=True
        )
        return {
            "groups": groups[:limit],
            "threshold": min_overlap,
            "min_shared": min_shared,
            "pair_count": pair_count,
            "max_containment": max_containment,
        }

    def replace_channel_meta(self, rows: List[dict]):
        """Upsert channel_meta rows (list of dicts keyed by column name)."""
        cols = ["channel_id", "title", "username", "chat_type", "member_count",
                "unread_count", "is_member", "is_dead", "dead_reason",
                "archived", "muted", "message_count", "last_message_date",
                "last_probed"]
        placeholders = ", ".join("?" for _ in cols)
        updates = ", ".join(f"{c}=excluded.{c}" for c in cols if c != "channel_id")
        with self._lock:
            self.conn.executemany(
                f"""INSERT INTO channel_meta ({", ".join(cols)})
                    VALUES ({placeholders})
                    ON CONFLICT(channel_id) DO UPDATE SET {updates}""",
                [tuple(r.get(c, 0 if c in (
                    "member_count", "unread_count", "is_member", "is_dead",
                    "archived", "muted", "message_count") else "") for c in cols)
                 for r in rows],
            )
            self.conn.commit()

    def get_channel_meta(self) -> List[dict]:
        """Return all channel_meta rows as dicts."""
        cursor = self.conn.execute("SELECT * FROM channel_meta")
        columns = [d[0] for d in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]

    def delete_channel(self, channel_id: int) -> int:
        """Prune a channel from the index (local only; no Telegram effect).

        Removes its messages (FTS rows drop via trigger), hashes, sync state,
        metadata and overlap rows. Returns number of messages deleted.
        """
        with self._lock:
            cursor = self.conn.execute(
                "SELECT COUNT(*) FROM messages WHERE channel_id = ?", (channel_id,)
            )
            count = cursor.fetchone()[0]
            self.conn.execute(
                "DELETE FROM message_hash WHERE channel_id = ?", (channel_id,)
            )
            self.conn.execute(
                "DELETE FROM messages WHERE channel_id = ?", (channel_id,)
            )
            self.conn.execute(
                "DELETE FROM sync_state WHERE channel_id = ?", (channel_id,)
            )
            self.conn.execute(
                "DELETE FROM sync_gaps WHERE channel_id = ?", (channel_id,)
            )
            self.conn.execute(
                "DELETE FROM message_links WHERE channel_id = ?", (channel_id,)
            )
            self.conn.execute(
                "DELETE FROM channel_meta WHERE channel_id = ?", (channel_id,)
            )
            self.conn.execute(
                "DELETE FROM channel_overlap WHERE channel_a = ? OR channel_b = ?",
                (channel_id, channel_id),
            )
            self.conn.commit()
        return count

    def close(self):
        """Close the database connection."""
        if self.conn:
            self.conn.close()
