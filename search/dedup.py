"""Cross-channel content de-duplication.

Many Telegram channels are run by bots that repost identical (or barely
altered) text. This module quantifies how much *message content* is shared
between channels so the user can decide which redundant channels to leave.

Pipeline
--------
1. ``hash_unhashed`` walks every message that does not yet have a row in
   ``message_hash`` and stores two fingerprints:
     * ``norm_hash`` - a stable digest of the normalized text (exact match).
     * ``simhash``   - a 64-bit SimHash for near-duplicate detection.
   Messages whose normalized text is too short to be meaningful get a row
   with ``norm_hash = NULL`` / ``simhash = NULL`` so they are never rescanned.

2. ``compute_overlap`` counts, per channel pair (always ``channel_a <
   channel_b``), how many distinct content fingerprints they share and writes
   the result into ``channel_overlap``.

Threading / locking
-------------------
``run_dedup`` runs in a *worker thread* (driven from the Flask web layer),
never on the asyncio loop. It opens its own ``sqlite3`` connection from the
db path with ``check_same_thread=False`` and ``journal_mode=WAL``, and commits
in modest batches so it never holds a long write lock that would stall the
live indexer.

Dependencies are deliberately limited to the standard library
(``hashlib``, ``re``, ``sqlite3``, ``logging``, ``datetime``); no rapidfuzz.

SCHEMA NOTE: ``messages`` carries AFTER-UPDATE FTS triggers, so this module
only ever reads from ``messages`` and writes to the side tables
``message_hash`` and ``channel_overlap``.
"""

import hashlib
import logging
import re
import sqlite3
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger("search.dedup")

# ---------------------------------------------------------------------------
# Tuning constants
# ---------------------------------------------------------------------------

# How many messages to hash per transaction. Small enough to keep write locks
# short (so live indexing can interleave), large enough to amortise commits.
HASH_BATCH = 5000

# 64-bit mask, used to keep SimHash values inside an unsigned 64-bit range and
# to fold per-token hashes down to 64 bits.
MASK64 = (1 << 64) - 1

# SimHash LSH banding: split the 64-bit signature into 4 bands of 16 bits.
# Two messages can only be near-duplicates (Hamming distance <= near_hamming,
# with near_hamming small) if they collide in at least one band, so banding is
# a sound pre-filter that keeps the candidate set tiny.
SIMHASH_BANDS = 4
SIMHASH_BAND_BITS = 16
SIMHASH_BAND_MASK = (1 << SIMHASH_BAND_BITS) - 1

# Safety cap: if a single LSH bucket grows past this, comparing every pair
# inside it (O(n^2)) gets expensive. We skip oversized buckets - near-dup is
# best-effort enrichment, not the primary (exact) signal.
SIMHASH_MAX_BUCKET = 400


# ---------------------------------------------------------------------------
# Text normalization & hashing
# ---------------------------------------------------------------------------

# Pre-compiled patterns (module-level so they are compiled once).
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_TME_RE = re.compile(r"\b(?:t\.me|telegram\.me|telegram\.dog)/\S+", re.IGNORECASE)
# @handle followed by a "link-ish" suffix (/path or ?query) -> treat as a link.
_AT_LINK_RE = re.compile(r"@[A-Za-z0-9_]+(?:[/?]\S*)?", re.IGNORECASE)
# Keep only word characters and whitespace; everything else (punctuation,
# emoji, symbols, most CJK punctuation) is dropped. ``re.UNICODE`` is the
# default in Python 3, so ``\w`` keeps letters from any script.
_NON_WORD_RE = re.compile(r"[^\w\s]", re.UNICODE)
_WS_RE = re.compile(r"\s+")
_WORD_RE = re.compile(r"\w+", re.UNICODE)

# Common bot footer / promo lines to strip (best-effort, conservative).
_FOOTER_RES = [
    re.compile(r"(?im)^\s*(?:join|subscribe|follow|share)\b.*$"),
    re.compile(r"(?im)^\s*(?:via|powered by|forwarded from)\b.*$"),
    re.compile(r"(?im)^\s*\W*(?:ad|sponsored|promo)\W*$"),
]


def normalize_text(
    text: str,
    filename: str = "",
    *,
    strip_urls: bool = True,
    min_length: int = 12,
) -> Optional[str]:
    """Normalize message content into a comparable canonical form.

    Combines ``text`` and ``filename``, lowercases, optionally strips links and
    @-mention links, removes emoji/punctuation, collapses whitespace and trims
    common promo footers.

    Args:
        text: The message body.
        filename: Attached file name (folded in so media reposts collide too).
        strip_urls: When True, remove http(s) URLs, t.me links and @handle
            links before hashing (bot reposts often differ only by link).
        min_length: Minimum length of the cleaned string. Shorter results are
            treated as noise.

    Returns:
        The normalized string, or ``None`` if it is shorter than ``min_length``
        (signalling "skip hashing").
    """
    parts = [p for p in (text or "", filename or "") if p]
    if not parts:
        return None
    combined = " ".join(parts).lower()

    if strip_urls:
        combined = _URL_RE.sub(" ", combined)
        combined = _TME_RE.sub(" ", combined)
        combined = _AT_LINK_RE.sub(" ", combined)

    for footer_re in _FOOTER_RES:
        combined = footer_re.sub(" ", combined)

    combined = _NON_WORD_RE.sub(" ", combined)
    combined = _WS_RE.sub(" ", combined).strip()

    if len(combined) < min_length:
        return None
    return combined


def content_hash(normalized: str) -> str:
    """Return a stable hex digest of the normalized string.

    Uses blake2b truncated to 128 bits - plenty to make accidental collisions
    negligible while keeping the index column compact. Deterministic across
    processes and platforms (unlike Python's salted ``hash``).
    """
    return hashlib.blake2b(normalized.encode("utf-8"), digest_size=16).hexdigest()


def _token_hash64(token: str) -> int:
    """Hash a token to a stable unsigned 64-bit integer."""
    digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "big")


def simhash64(normalized: str) -> int:
    """Compute a 64-bit SimHash over the word tokens of ``normalized``.

    Standard Charikar SimHash: every token is hashed to 64 bits; for each bit
    position we add the token's weight (its frequency) if the bit is set, else
    subtract it. The output bit is 1 where the accumulated sum is positive.

    The result is returned as a *signed* 64-bit Python int (range
    ``-2**63 .. 2**63-1``) so it fits SQLite's signed INTEGER column directly -
    a raw unsigned value with the high bit set would overflow SQLite. Use
    ``_to_unsigned64`` to fold a stored value back to its unsigned form before
    computing Hamming distance; distance is invariant to the representation, so
    near-duplicate detection is unaffected either way.
    """
    tokens = _WORD_RE.findall(normalized)
    if not tokens:
        return 0

    # Weight by frequency so repeated tokens contribute proportionally.
    freqs: dict = {}
    for tok in tokens:
        freqs[tok] = freqs.get(tok, 0) + 1

    bit_sums = [0] * 64
    for tok, weight in freqs.items():
        h = _token_hash64(tok)
        for bit in range(64):
            if (h >> bit) & 1:
                bit_sums[bit] += weight
            else:
                bit_sums[bit] -= weight

    result = 0
    for bit in range(64):
        if bit_sums[bit] > 0:
            result |= 1 << bit
    return _to_signed64(result)


def _to_signed64(value: int) -> int:
    """Fold an unsigned 64-bit int into SQLite's signed INTEGER range."""
    value &= MASK64
    if value >= (1 << 63):
        value -= 1 << 64
    return value


def _to_unsigned64(value: int) -> int:
    """Fold a (possibly signed) 64-bit int back to unsigned."""
    return value & MASK64


def _hamming(a: int, b: int) -> int:
    """Hamming distance between two 64-bit integers."""
    return ((a ^ b) & MASK64).bit_count()


# ---------------------------------------------------------------------------
# Hashing pass
# ---------------------------------------------------------------------------


def hash_unhashed(conn: sqlite3.Connection, config: dict, progress=None) -> int:
    """Fingerprint every message that lacks a ``message_hash`` row.

    Paginates by ``messages.id`` (tracking the last id seen) so progress is
    monotonic and resumable, committing once per ``HASH_BATCH`` rows.

    Args:
        conn: A connection owned by the calling thread.
        config: Dedup config (``strip_urls``, ``min_text_length``).
        progress: Optional ``callable(done, total)`` for UI feedback.

    Returns:
        Number of messages newly hashed (rows inserted into ``message_hash``).
    """
    strip_urls = bool(config.get("strip_urls", True))
    min_length = int(config.get("min_text_length", 12))

    total = conn.execute(
        "SELECT COUNT(*) FROM messages m "
        "WHERE NOT EXISTS (SELECT 1 FROM message_hash h WHERE h.id = m.id)"
    ).fetchone()[0]
    if progress:
        progress(0, total)
    if total == 0:
        return 0

    done = 0
    last_id = 0
    while True:
        rows = conn.execute(
            "SELECT m.id, m.channel_id, m.text, m.filename "
            "FROM messages m "
            "WHERE m.id > ? "
            "  AND NOT EXISTS (SELECT 1 FROM message_hash h WHERE h.id = m.id) "
            "ORDER BY m.id LIMIT ?",
            (last_id, HASH_BATCH),
        ).fetchall()
        if not rows:
            break

        batch = []
        for row_id, channel_id, text, filename in rows:
            normalized = normalize_text(
                text or "",
                filename or "",
                strip_urls=strip_urls,
                min_length=min_length,
            )
            if normalized is None:
                # Record a NULL-hash sentinel so this message is never rescanned.
                batch.append((row_id, channel_id, None, None))
            else:
                # SimHash is stored as the unsigned int; SQLite re-encodes it as
                # signed internally, which is fine (see simhash64 docstring).
                batch.append(
                    (row_id, channel_id, content_hash(normalized),
                     simhash64(normalized))
                )

        conn.executemany(
            "INSERT OR IGNORE INTO message_hash(id, channel_id, norm_hash, simhash) "
            "VALUES (?, ?, ?, ?)",
            batch,
        )
        conn.commit()

        last_id = rows[-1][0]
        done += len(rows)
        if progress:
            progress(min(done, total), total)

    logger.info("hash_unhashed: hashed %d messages", done)
    return done


# ---------------------------------------------------------------------------
# Overlap computation
# ---------------------------------------------------------------------------


def _distinct_hash_counts(conn: sqlite3.Connection) -> dict:
    """Map ``channel_id -> number of DISTINCT non-null norm_hash`` values.

    This is the denominator for the overlap/jaccard ratios: a channel's content
    "size" is its count of distinct normalized messages.
    """
    counts: dict = {}
    for channel_id, n in conn.execute(
        "SELECT channel_id, COUNT(DISTINCT norm_hash) "
        "FROM message_hash WHERE norm_hash IS NOT NULL "
        "GROUP BY channel_id"
    ):
        counts[channel_id] = n
    return counts


def _compute_exact(conn: sqlite3.Connection) -> dict:
    """Count shared *exact* content per channel pair.

    Strategy: pre-filter to norm_hashes that span more than one channel (a TEMP
    table), then self-join the distinct ``(channel_id, norm_hash)`` rows on
    ``norm_hash`` with ``channel_a < channel_b``. Most messages are unique, so
    the pre-filter keeps the self-join small.

    Returns:
        ``{(channel_a, channel_b): shared_exact}``.
    """
    conn.execute("DROP TABLE IF EXISTS dup_hash")
    conn.execute(
        "CREATE TEMP TABLE dup_hash AS "
        "SELECT norm_hash FROM message_hash "
        "WHERE norm_hash IS NOT NULL "
        "GROUP BY norm_hash HAVING COUNT(DISTINCT channel_id) > 1"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_dup_hash ON dup_hash(norm_hash)"
    )

    # Distinct (channel, hash) pairs restricted to cross-channel hashes.
    conn.execute("DROP TABLE IF EXISTS dup_ch")
    conn.execute(
        "CREATE TEMP TABLE dup_ch AS "
        "SELECT DISTINCT mh.channel_id AS channel_id, mh.norm_hash AS norm_hash "
        "FROM message_hash mh "
        "JOIN dup_hash d ON d.norm_hash = mh.norm_hash "
        "WHERE mh.norm_hash IS NOT NULL"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_dup_ch ON dup_ch(norm_hash)")

    exact: dict = {}
    for ch_a, ch_b, shared in conn.execute(
        "SELECT a.channel_id, b.channel_id, COUNT(*) "
        "FROM dup_ch a JOIN dup_ch b "
        "  ON a.norm_hash = b.norm_hash AND a.channel_id < b.channel_id "
        "GROUP BY a.channel_id, b.channel_id"
    ):
        exact[(ch_a, ch_b)] = shared

    conn.execute("DROP TABLE IF EXISTS dup_ch")
    conn.execute("DROP TABLE IF EXISTS dup_hash")
    return exact


def _compute_near(conn: sqlite3.Connection, near_hamming: int) -> dict:
    """Count shared *near-duplicate* content per channel pair via SimHash LSH.

    Implementation (best-effort, bounded):
      * Load distinct ``(channel_id, simhash)`` rows. Distinct collapses exact
        reposts within and across channels to one fingerprint each.
      * Bucket fingerprints by each of ``SIMHASH_BANDS`` 16-bit bands. Two
        near-duplicates (small Hamming distance) must agree on at least one
        band, so this is a sound candidate generator.
      * Within each bucket, compare candidate pairs; if they belong to
        different channels and their Hamming distance is ``<= near_hamming``,
        record the (channel_a, channel_b) fingerprint pair.
      * Buckets larger than ``SIMHASH_MAX_BUCKET`` are skipped to bound the
        O(n^2) inner comparison (near-dup is enrichment, not the primary
        signal).

    De-duplication of (a-fingerprint, b-fingerprint) pairs across bands avoids
    double counting when two fingerprints collide in more than one band.

    Caveat: near counts are computed over DISTINCT fingerprints, and a
    near-pair whose two sides are also *exactly* equal is impossible here
    (exact equality means identical simhash, hence Hamming 0 within the same
    fingerprint, never across two distinct fingerprints). So ``shared_near``
    counts only genuinely *near-but-not-exact* fingerprint pairs and does not
    double-count exact matches. It is reported separately from ``shared_exact``.

    Returns:
        ``{(channel_a, channel_b): shared_near}``.
    """
    if near_hamming <= 0:
        return {}

    # Distinct fingerprints per channel. Each entry: (channel_id, unsigned_sim).
    fingerprints = []
    for channel_id, sim in conn.execute(
        "SELECT DISTINCT channel_id, simhash FROM message_hash "
        "WHERE simhash IS NOT NULL"
    ):
        fingerprints.append((channel_id, _to_unsigned64(sim)))

    if not fingerprints:
        return {}

    # Build LSH buckets: one dict per band, keyed by the band's 16-bit value.
    buckets = [dict() for _ in range(SIMHASH_BANDS)]
    for idx, (_, sim) in enumerate(fingerprints):
        for band in range(SIMHASH_BANDS):
            key = (sim >> (band * SIMHASH_BAND_BITS)) & SIMHASH_BAND_MASK
            buckets[band].setdefault(key, []).append(idx)

    # Collect candidate fingerprint-index pairs (dedup across bands).
    seen_pairs = set()
    near_pairs: dict = {}
    for band_buckets in buckets:
        for members in band_buckets.values():
            n = len(members)
            if n < 2 or n > SIMHASH_MAX_BUCKET:
                continue
            for i in range(n):
                idx_i = members[i]
                ch_i, sim_i = fingerprints[idx_i]
                for j in range(i + 1, n):
                    idx_j = members[j]
                    pair_key = (idx_i, idx_j) if idx_i < idx_j else (idx_j, idx_i)
                    if pair_key in seen_pairs:
                        continue
                    seen_pairs.add(pair_key)

                    ch_j, sim_j = fingerprints[idx_j]
                    if ch_i == ch_j:
                        continue
                    if _hamming(sim_i, sim_j) > near_hamming:
                        continue

                    a, b = (ch_i, ch_j) if ch_i < ch_j else (ch_j, ch_i)
                    near_pairs[(a, b)] = near_pairs.get((a, b), 0) + 1

    return near_pairs


def compute_overlap(conn: sqlite3.Connection, config: dict) -> int:
    """Recompute ``channel_overlap`` from ``message_hash``.

    Combines exact overlap (shared norm_hash) and, when ``near_duplicate`` is
    enabled, near-duplicate overlap (SimHash LSH). Writes one row per channel
    pair that has any exact overlap (``shared_exact >= 1``); query-time filters
    apply ``min_shared``.

    Returns:
        Number of pairs written.
    """
    near_enabled = bool(config.get("near_duplicate", True))
    near_hamming = int(config.get("near_hamming", 3))

    counts = _distinct_hash_counts(conn)
    exact = _compute_exact(conn)
    near = _compute_near(conn, near_hamming) if near_enabled else {}

    computed_at = datetime.now(timezone.utc).isoformat()
    rows = []
    for (ch_a, ch_b), shared_exact in exact.items():
        count_a = counts.get(ch_a, 0)
        count_b = counts.get(ch_b, 0)
        shared_near = near.get((ch_a, ch_b), 0)

        overlap_a_in_b = shared_exact / count_a if count_a else 0.0
        overlap_b_in_a = shared_exact / count_b if count_b else 0.0
        union = count_a + count_b - shared_exact
        jaccard = shared_exact / union if union > 0 else 0.0

        rows.append((
            ch_a, ch_b, shared_exact, shared_near, count_a, count_b,
            overlap_a_in_b, overlap_b_in_a, jaccard, computed_at,
        ))

    conn.execute("DELETE FROM channel_overlap")
    if rows:
        conn.executemany(
            "INSERT INTO channel_overlap "
            "(channel_a, channel_b, shared_exact, shared_near, count_a, "
            " count_b, overlap_a_in_b, overlap_b_in_a, jaccard, computed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
    conn.commit()

    logger.info("compute_overlap: wrote %d channel pairs", len(rows))
    return len(rows)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def run_dedup(db_path: str, config: dict, progress=None, on_phase=None) -> dict:
    """Run the full dedup pass from a worker thread.

    Opens its own WAL connection, hashes unhashed messages, recomputes the
    channel overlap table, and always closes the connection. Never raises -
    failures are logged and returned in the result dict.

    Args:
        db_path: Path to the search index sqlite file.
        config: Dedup config dict (config.yaml ``dedup:`` section).
        progress: Optional ``callable(done, total)`` for the hashing phase.
        on_phase: Optional ``callable(phase_name)`` invoked as each phase
            ("hashing", "overlap") begins, for live status reporting.

    Returns:
        On success: ``{"hashed": n, "pairs": p, "channels": c, "ok": True}``.
        On failure: ``{"ok": False, "error": "<message>"}``.
    """
    conn = None
    try:
        conn = sqlite3.connect(db_path, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        # Wait for the live indexer's short writes rather than failing with
        # "database is locked" while this worker holds the WAL writer.
        conn.execute("PRAGMA busy_timeout=15000")

        if on_phase:
            on_phase("hashing")
        hashed = hash_unhashed(conn, config, progress=progress)
        if on_phase:
            on_phase("overlap")
        pairs = compute_overlap(conn, config)

        channels = conn.execute(
            "SELECT COUNT(DISTINCT channel_id) FROM message_hash "
            "WHERE norm_hash IS NOT NULL"
        ).fetchone()[0]

        return {"hashed": hashed, "pairs": pairs, "channels": channels, "ok": True}
    except Exception as exc:  # noqa: BLE001 - report any failure to caller
        logger.exception("run_dedup failed: %s", exc)
        return {"ok": False, "error": str(exc)}
    finally:
        if conn is not None:
            conn.close()
