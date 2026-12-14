"""Unit tests for search.dedup.

Focused, dependency-light tests for the pure functions (normalize_text,
content_hash, simhash64) plus a small in-memory end-to-end check of the
hashing + overlap pass. Runs under pytest *or* standalone:

    python -m pytest tests/test_dedup.py -q
    python tests/test_dedup.py
"""

import os
import sqlite3
import sys

# Allow running as a plain script (python tests/test_dedup.py) by putting the
# project root on sys.path.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from search.dedup import (  # noqa: E402
    compute_overlap,
    content_hash,
    hash_unhashed,
    normalize_text,
    simhash64,
)


_MASK64 = (1 << 64) - 1


def _hamming(a: int, b: int) -> int:
    # Mask to 64 bits: simhash64 returns a signed value (SQLite INTEGER range),
    # so a raw XOR of a negative and positive value would have spurious bits.
    return ((a ^ b) & _MASK64).bit_count()


# ---------------------------------------------------------------------------
# normalize_text
# ---------------------------------------------------------------------------


def test_normalize_strips_urls():
    cleaned = normalize_text(
        "Breaking news here http://example.com/path?x=1 and t.me/somechannel",
        strip_urls=True,
        min_length=5,
    )
    assert cleaned is not None
    assert "http" not in cleaned
    assert "example.com" not in cleaned
    assert "t.me" not in cleaned
    assert "breaking news here" in cleaned


def test_normalize_strips_at_links():
    # @handle followed by a /path is treated as a link and removed. (Sentence
    # avoids leading "join/subscribe/..." words which the footer stripper eats.)
    cleaned = normalize_text(
        "Great deals available via @somechannel/now every single day here",
        strip_urls=True,
        min_length=5,
    )
    assert cleaned is not None
    assert "somechannel" not in cleaned


def test_normalize_short_text_returns_none():
    assert normalize_text("hi", min_length=12) is None
    # Whitespace / punctuation only -> None.
    assert normalize_text("!!! ... ???", min_length=12) is None
    # Empty inputs -> None.
    assert normalize_text("", "", min_length=12) is None


def test_normalize_is_case_insensitive():
    a = normalize_text("The Quick Brown Fox Jumps", min_length=5)
    b = normalize_text("the quick BROWN fox JUMPS", min_length=5)
    assert a is not None and b is not None
    assert a == b


def test_normalize_folds_in_filename():
    cleaned = normalize_text("", "important_report_2026.pdf", min_length=5)
    assert cleaned is not None
    assert "important" in cleaned


def test_normalize_removes_emoji_and_punctuation():
    cleaned = normalize_text("Hello, world! 🚀🔥 Great news.", min_length=5)
    assert cleaned is not None
    assert "," not in cleaned
    assert "!" not in cleaned
    assert "🚀" not in cleaned
    assert "hello world great news" == cleaned


def test_normalize_collapses_whitespace():
    cleaned = normalize_text("too    many\n\nspaces   here now", min_length=5)
    assert cleaned == "too many spaces here now"


# ---------------------------------------------------------------------------
# content_hash
# ---------------------------------------------------------------------------


def test_content_hash_is_stable_and_hex():
    h1 = content_hash("the quick brown fox")
    h2 = content_hash("the quick brown fox")
    assert h1 == h2
    # Hex digest.
    int(h1, 16)
    assert len(h1) == 32  # 16-byte digest -> 32 hex chars.


def test_content_hash_equal_inputs_equal_outputs():
    norm = normalize_text("Same Content Here Repeated", min_length=5)
    assert norm is not None
    assert content_hash(norm) == content_hash(norm)


def test_content_hash_different_inputs_differ():
    assert content_hash("alpha beta gamma") != content_hash("delta epsilon zeta")


# ---------------------------------------------------------------------------
# simhash64
# ---------------------------------------------------------------------------


def test_simhash_identical_strings_distance_zero():
    s = "the quick brown fox jumps over the lazy dog repeatedly"
    assert _hamming(simhash64(s), simhash64(s)) == 0


def test_simhash_small_edit_small_distance():
    base = (
        "the quick brown fox jumps over the lazy dog while the sun is shining "
        "brightly over the green meadow near the river"
    )
    edited = base + " today"  # one extra word.
    dist = _hamming(simhash64(base), simhash64(edited))
    assert dist <= 3, f"expected small Hamming distance, got {dist}"


def test_simhash_unrelated_strings_large_distance():
    a = "the quick brown fox jumps over the lazy dog in the morning sunshine"
    b = "completely different unrelated content about cooking pasta and pizza"
    dist = _hamming(simhash64(a), simhash64(b))
    assert dist >= 10, f"expected large Hamming distance, got {dist}"


def test_simhash_fits_sqlite_signed_64():
    # simhash64 returns a signed 64-bit value so it fits SQLite's INTEGER.
    val = simhash64("any reasonable amount of normalized content here please")
    assert -(1 << 63) <= val <= (1 << 63) - 1


def test_simhash_empty_is_zero():
    assert simhash64("") == 0


# ---------------------------------------------------------------------------
# End-to-end (in-memory DB): hashing + overlap
# ---------------------------------------------------------------------------


def _make_db() -> sqlite3.Connection:
    """Build the minimal subset of schema used by dedup (no FTS triggers)."""
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE messages ("
        " id INTEGER PRIMARY KEY, message_id INTEGER, channel_id INTEGER,"
        " channel_title TEXT, text TEXT, filename TEXT, media_type TEXT,"
        " date TEXT, sender_name TEXT)"
    )
    conn.execute(
        "CREATE TABLE message_hash ("
        " id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL,"
        " norm_hash TEXT, simhash INTEGER)"
    )
    conn.execute(
        "CREATE TABLE channel_overlap ("
        " channel_a INTEGER, channel_b INTEGER, shared_exact INTEGER,"
        " shared_near INTEGER, count_a INTEGER, count_b INTEGER,"
        " overlap_a_in_b REAL, overlap_b_in_a REAL, jaccard REAL,"
        " computed_at TEXT, PRIMARY KEY(channel_a, channel_b))"
    )
    return conn


def _insert(conn, mid, cid, text, filename=""):
    conn.execute(
        "INSERT INTO messages(message_id, channel_id, text, filename) "
        "VALUES (?, ?, ?, ?)",
        (mid, cid, text, filename),
    )


def test_end_to_end_exact_overlap():
    conn = _make_db()
    config = {"min_text_length": 12, "strip_urls": True,
              "near_duplicate": True, "near_hamming": 3, "min_shared": 1}

    # Channel 100 and 200 share two messages; channel 100 has one unique.
    shared_a = "Important market update arriving very soon stay tuned everyone"
    shared_b = "Daily report covering all the latest happenings worldwide today"
    unique = "A totally unique announcement only present in this one channel here"

    _insert(conn, 1, 100, shared_a)
    _insert(conn, 2, 100, shared_b)
    _insert(conn, 3, 100, unique)
    _insert(conn, 4, 200, shared_a)
    _insert(conn, 5, 200, shared_b)
    # A too-short message -> should get a NULL hash sentinel, not crash.
    _insert(conn, 6, 200, "hi")
    conn.commit()

    hashed = hash_unhashed(conn, config)
    assert hashed == 6  # all six rows get a message_hash row (one is NULL).

    # The short message is recorded with NULL hash.
    null_count = conn.execute(
        "SELECT COUNT(*) FROM message_hash WHERE norm_hash IS NULL"
    ).fetchone()[0]
    assert null_count == 1

    # Running again hashes nothing (sentinels prevent rescans).
    assert hash_unhashed(conn, config) == 0

    pairs = compute_overlap(conn, config)
    assert pairs == 1

    row = conn.execute(
        "SELECT channel_a, channel_b, shared_exact, count_a, count_b, jaccard "
        "FROM channel_overlap"
    ).fetchone()
    ch_a, ch_b, shared_exact, count_a, count_b, jaccard = row
    assert (ch_a, ch_b) == (100, 200)  # channel_a < channel_b enforced.
    assert shared_exact == 2
    assert count_a == 3  # 100 has 3 distinct non-null hashes.
    assert count_b == 2  # 200 has 2 (short message excluded).
    # jaccard = 2 / (3 + 2 - 2) = 2/3.
    assert abs(jaccard - (2 / 3)) < 1e-9
    conn.close()


def test_end_to_end_no_overlap_writes_nothing():
    conn = _make_db()
    config = {"min_text_length": 12, "strip_urls": True,
              "near_duplicate": False, "near_hamming": 3, "min_shared": 1}
    _insert(conn, 1, 1, "First channel has its own distinct content always here")
    _insert(conn, 2, 2, "Second channel speaks about entirely separate matters now")
    conn.commit()
    hash_unhashed(conn, config)
    assert compute_overlap(conn, config) == 0
    conn.close()


def _run_all():
    """Run every test function in this module (standalone fallback)."""
    funcs = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]
    failures = 0
    for fn in funcs:
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except AssertionError as exc:
            failures += 1
            print(f"FAIL {fn.__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"ERROR {fn.__name__}: {exc!r}")
    print(f"\n{len(funcs) - failures}/{len(funcs)} passed")
    return failures


if __name__ == "__main__":
    sys.exit(1 if _run_all() else 0)
