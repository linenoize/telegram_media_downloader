"""Query-time translation for cross-language search."""

import logging
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set

logger = logging.getLogger("search.translator")


@dataclass
class QueryVariants:
    """Holds the original query and its translations."""
    original: str
    source_lang: str = "en"
    translations: Dict[str, str] = field(default_factory=dict)

    def all_texts(self) -> List[str]:
        """Return deduplicated list of original + all translations."""
        seen = {self.original.lower()}
        texts = [self.original]
        for t in self.translations.values():
            if t.lower() not in seen:
                seen.add(t.lower())
                texts.append(t)
        return texts

    def all_tokens(self) -> Set[str]:
        """Return set of all whitespace-split tokens from all text variants."""
        tokens = set()
        for text in self.all_texts():
            for token in text.strip().split():
                if token:
                    tokens.add(token)
        return tokens

    @property
    def translated_languages(self) -> List[str]:
        """Language codes that have translations (excluding source)."""
        return [lang for lang, t in self.translations.items()
                if t.lower() != self.original.lower()]


class TranslationManager:
    """Manages query translation with caching for cross-language search."""

    def __init__(self, db_conn: sqlite3.Connection, enabled: bool, config: dict):
        self.conn = db_conn
        self.enabled = enabled
        self.sample_size = config.get("sample_size", 200)
        self.cache_ttl = config.get("cache_ttl", 3600)
        self.extra_languages: List[str] = config.get("extra_languages", [])

        self._index_languages: Optional[Set[str]] = None
        self._index_languages_time: float = 0

    def initialize(self):
        """Create the translation cache table."""
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS translation_cache (
                query_text TEXT NOT NULL,
                direction TEXT NOT NULL,
                translated TEXT NOT NULL,
                created_at REAL NOT NULL,
                PRIMARY KEY (query_text, direction)
            )
        """)
        self.conn.commit()
        logger.info("Translation manager initialized (enabled=%s)", self.enabled)

    def detect_index_languages(self) -> Set[str]:
        """Sample indexed messages to detect which languages are present.

        Results are cached in-memory for cache_ttl seconds.
        """
        now = time.time()
        if (self._index_languages is not None
                and now - self._index_languages_time < self.cache_ttl):
            return self._index_languages

        try:
            from langdetect import detect, LangDetectException
        except ImportError:
            logger.warning("langdetect not installed, cannot detect index languages")
            self._index_languages = set()
            self._index_languages_time = now
            return self._index_languages

        cursor = self.conn.execute(
            "SELECT text FROM messages WHERE length(text) > 20 "
            "ORDER BY RANDOM() LIMIT ?",
            (self.sample_size,)
        )
        rows = cursor.fetchall()
        if not rows:
            self._index_languages = set()
            self._index_languages_time = now
            return self._index_languages

        lang_counts: Dict[str, int] = {}
        for (text,) in rows:
            try:
                lang = detect(text)
                lang_counts[lang] = lang_counts.get(lang, 0) + 1
            except LangDetectException:
                continue

        total = len(rows)
        threshold = max(1, int(total * 0.03))
        detected = {lang for lang, count in lang_counts.items()
                    if count >= threshold}

        self._index_languages = detected
        self._index_languages_time = now
        logger.info("Detected index languages: %s (from %d samples)",
                     detected, total)
        return detected

    def detect_query_language(self, query: str) -> str:
        """Detect the language of a query string."""
        try:
            from langdetect import detect, LangDetectException
            return detect(query)
        except ImportError:
            return "en"
        except LangDetectException:
            return "en"

    def translate_query(self, query: str, source: str, target: str) -> Optional[str]:
        """Translate a query string, using cache when available.

        Returns None on any failure (network, rate limit, etc).
        """
        if source == target:
            return query

        direction = f"{source}->{target}"
        query_lower = query.lower()

        # Check cache
        cursor = self.conn.execute(
            "SELECT translated, created_at FROM translation_cache "
            "WHERE query_text = ? AND direction = ?",
            (query_lower, direction)
        )
        row = cursor.fetchone()
        if row:
            translated, created_at = row
            if time.time() - created_at < self.cache_ttl:
                return translated

        # Call translation API
        try:
            from deep_translator import GoogleTranslator
            result = GoogleTranslator(source=source, target=target).translate(query)
            if result:
                self.conn.execute(
                    "INSERT OR REPLACE INTO translation_cache "
                    "(query_text, direction, translated, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (query_lower, direction, result, time.time())
                )
                self.conn.commit()
                logger.debug("Translated '%s' [%s->%s]: '%s'",
                             query, source, target, result)
                return result
        except ImportError:
            logger.warning("deep-translator not installed")
        except Exception as e:
            logger.warning("Translation failed [%s->%s]: %s", source, target, e)

        return None

    def expand_query(self, query: str) -> QueryVariants:
        """Translate query into all detected index languages.

        Returns QueryVariants with original query always present.
        On any failure, returns variants with just the original.
        """
        if not self.enabled:
            return QueryVariants(original=query)

        source_lang = self.detect_query_language(query)
        variants = QueryVariants(original=query, source_lang=source_lang)

        try:
            index_langs = self.detect_index_languages()
        except Exception as e:
            logger.warning("Failed to detect index languages: %s", e)
            return variants

        # Merge with extra languages from config
        target_langs = index_langs | set(self.extra_languages)
        # Remove source language
        target_langs.discard(source_lang)

        if not target_langs:
            return variants

        for target in target_langs:
            try:
                translated = self.translate_query(query, source_lang, target)
                if translated and translated.lower() != query.lower():
                    variants.translations[target] = translated
            except Exception as e:
                logger.debug("Skipping translation to %s: %s", target, e)

        if variants.translations:
            logger.info("Expanded '%s' (%s) -> %s",
                         query, source_lang, list(variants.translations.keys()))

        return variants
