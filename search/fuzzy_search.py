"""Fuzzy search engine — FTS5 pre-filter + rapidfuzz re-ranking."""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, List, Optional

from rapidfuzz import fuzz

from search.database import SearchDatabase

if TYPE_CHECKING:
    from search.translator import QueryVariants

logger = logging.getLogger("search.fuzzy_search")


@dataclass
class SearchResult:
    """A single search result with match metadata."""
    message_id: int
    channel_id: int
    channel_title: str
    text: str
    filename: str
    media_type: str
    date: str
    sender_name: str
    score: float
    match_field: str
    preview: str = ""
    message_link: str = ""


def _build_message_link(channel_id: int, message_id: int) -> str:
    """Build a Telegram deep link for a message.

    For channels/supergroups the link format is:
    https://t.me/c/{channel_id}/{message_id}
    The channel_id in the URL uses the short form (without -100 prefix).
    """
    short_id = channel_id
    if short_id < 0:
        id_str = str(abs(short_id))
        if id_str.startswith("100"):
            id_str = id_str[3:]
        short_id = int(id_str)
    return f"https://t.me/c/{short_id}/{message_id}"


def _truncate_preview(text: str, max_length: int = 120) -> str:
    """Create a truncated preview of message text."""
    if not text:
        return "[no text]"
    text = text.replace("\n", " ").strip()
    if len(text) <= max_length:
        return text
    return text[:max_length - 3] + "..."


def _normalize_filename(filename: str) -> str:
    """Strip extension and replace separators with spaces for matching."""
    name = os.path.splitext(filename)[0]
    return re.sub(r"[_\-.]", " ", name)


def _score_candidate(query: str, text: str, filename: str) -> tuple:
    """Score a candidate using substring-first logic.

    Returns (score, match_field) where score is 0-100.

    Scoring priority:
    1. Exact substring (case-insensitive) in text or filename -> 100
    2. Normalized filename substring match -> 100
    3. partial_ratio fallback -> best partial window score
    """
    q_lower = query.lower()
    text_lower = text.lower() if text else ""
    fname_lower = filename.lower() if filename else ""

    text_score = 0
    file_score = 0

    # Exact substring checks
    if text_lower and q_lower in text_lower:
        text_score = 100
    if fname_lower and q_lower in fname_lower:
        file_score = 100

    # Normalized filename check
    if file_score < 100 and filename:
        norm = _normalize_filename(filename).lower()
        if q_lower in norm:
            file_score = 100

    # partial_ratio fallback for non-100 scores
    if text_score < 100 and text:
        text_score = max(text_score, fuzz.partial_ratio(query, text))
    if file_score < 100 and filename:
        file_score = max(file_score, fuzz.partial_ratio(query, filename))

    best = max(text_score, file_score)
    if file_score > text_score and file_score > 0:
        field = "filename"
    elif text_score > 0:
        field = "text"
    else:
        field = "both"

    return best, field


def _score_candidate_multilingual(
    variant_texts: List[str], text: str, filename: str
) -> tuple:
    """Score a candidate against multiple query variants.

    Returns the best (score, match_field) across all variants.
    """
    best_score = 0
    best_field = "both"
    for variant in variant_texts:
        score, field = _score_candidate(variant, text, filename)
        if score > best_score:
            best_score = score
            best_field = field
        if best_score >= 100:
            break
    return best_score, best_field


def fuzzy_search(
    db: SearchDatabase,
    query: str,
    threshold: int = 65,
    max_results: int = 10,
    exclude_chat_id: Optional[int] = None,
    query_variants: Optional[QueryVariants] = None,
) -> List[SearchResult]:
    """Execute a two-stage fuzzy search.

    Stage 1: FTS5 prefix search for fast candidate retrieval (up to 500 candidates).
    Stage 2: per-candidate substring + partial_ratio scoring, filtered by threshold.

    If FTS5 returns fewer than 20 candidates, also pull recent messages
    for a broader fuzzy scan.

    Args:
        db: SearchDatabase instance
        query: User's search query string
        threshold: Minimum fuzzy match score (0-100) to include
        max_results: Maximum results to return
        exclude_chat_id: If set, skip candidates from this chat

    Returns:
        List of SearchResult objects sorted by score descending.
    """
    if not query or not query.strip():
        return []

    query = query.strip()

    # Stage 1: FTS5 candidate retrieval
    has_translations = (query_variants is not None
                        and len(query_variants.translations) > 0)
    if has_translations:
        fts_candidates = db.fts_search_expanded(
            query_variants.all_tokens(), limit=500
        )
    else:
        fts_candidates = db.fts_search(query, limit=500)
    logger.debug(
        "FTS5 returned %d candidates for query '%s'", len(fts_candidates), query
    )

    # Supplement with broader fuzzy scan if FTS5 returned very few results
    if len(fts_candidates) < 20:
        broader = db.get_all_texts_for_fuzzy(limit=10000)
        seen = {(c["channel_id"], c["message_id"]) for c in fts_candidates}
        for msg in broader:
            key = (msg["channel_id"], msg["message_id"])
            if key not in seen:
                fts_candidates.append(msg)
                seen.add(key)
        logger.debug("Broadened candidate pool to %d messages", len(fts_candidates))

    if not fts_candidates:
        return []

    # Stage 2: per-candidate scoring
    results: List[SearchResult] = []
    seen_msgs = set()

    for candidate in fts_candidates:
        # Exclude command chat unless --here was used
        if exclude_chat_id is not None and candidate["channel_id"] == exclude_chat_id:
            continue

        msg_key = (candidate["channel_id"], candidate["message_id"])
        if msg_key in seen_msgs:
            continue
        seen_msgs.add(msg_key)

        if has_translations:
            score, match_field = _score_candidate_multilingual(
                query_variants.all_texts(),
                candidate.get("text", ""),
                candidate.get("filename", ""),
            )
        else:
            score, match_field = _score_candidate(
                query,
                candidate.get("text", ""),
                candidate.get("filename", ""),
            )

        if score < threshold:
            continue

        result = SearchResult(
            message_id=candidate["message_id"],
            channel_id=candidate["channel_id"],
            channel_title=candidate.get("channel_title", "Unknown"),
            text=candidate.get("text", ""),
            filename=candidate.get("filename", ""),
            media_type=candidate.get("media_type", "text"),
            date=candidate.get("date", ""),
            sender_name=candidate.get("sender_name", ""),
            score=round(score, 1),
            match_field=match_field,
            preview=_truncate_preview(candidate.get("text", "")),
            message_link=_build_message_link(
                candidate["channel_id"], candidate["message_id"]
            ),
        )
        results.append(result)

    results.sort(key=lambda r: r.score, reverse=True)
    results = results[:max_results]

    logger.info(
        "Fuzzy search for '%s': %d results above threshold %d",
        query, len(results), threshold,
    )
    return results


def format_results_message(results: List[SearchResult], query: str) -> str:
    """Format search results into a Telegram message string.

    Uses Telegram's HTML parse mode for formatting.
    """
    if not results:
        return f"No results found for <b>{query}</b>"

    lines = [f"<b>Search results for:</b> <i>{query}</i>\n"]

    for i, r in enumerate(results, 1):
        emoji = {
            "photo": "\U0001f5bc", "video": "\U0001f3ac",
            "document": "\U0001f4c4", "audio": "\U0001f3b5",
            "voice": "\U0001f3a4", "video_note": "\U0001f4f9",
            "animation": "\U0001f3ac", "text": "\U0001f4ac",
        }.get(r.media_type, "\U0001f4ce")

        if r.score >= 90:
            score_bar = "\U0001f7e2"
        elif r.score >= 75:
            score_bar = "\U0001f7e1"
        else:
            score_bar = "\U0001f7e0"

        date_str = ""
        if r.date:
            try:
                from datetime import datetime
                dt = datetime.fromisoformat(r.date)
                date_str = dt.strftime(" | %b %d, %Y")
            except (ValueError, TypeError):
                pass

        line = (
            f"<b>{i}.</b> {emoji} <b>{r.channel_title}</b>{date_str}\n"
            f"   {score_bar} Match: {r.score}%"
        )

        if r.filename:
            line += f" | <code>{r.filename}</code>"

        line += f"\n   {r.preview}\n"
        line += f'   <a href="{r.message_link}">Jump to message</a>\n'

        lines.append(line)

    lines.append(
        f"\n<i>Found {len(results)} results. Reply with a number to download.</i>"
    )
    return "\n".join(lines)
