"""English file names, and images named after the file they were posted with"""

import asyncio
import os
import re
import sqlite3
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Dict, List, Optional, Set, Tuple

import requests
from anyascii import anyascii
from loguru import logger

_TRANSLATE_URL = "https://translate.googleapis.com/translate_a/single"
_TRANSLATE_TIMEOUT = 8
# After a failed lookup, transliterate for a while instead of waiting on every file
_TRANSLATE_PAUSE = 600
_MAX_STEM = 120

# Posts keep the image and its file close together
_NEAR_IDS = 10
_NEAR_SECONDS = 600

# Archive volume endings ("name.part1", "name.7z.001") must survive translation
_VOLUME_SUFFIX = re.compile(
    r"(?:\.(?:part\d+|vol\d+(?:\+\d+)?|[rz]\d{2}|\d{3}|7z|zip|rar|tar))+$", re.I
)
# Common words that do not occur in English names; two of them mark a foreign name.
# Language detection libraries are unreliable on names this short.
_FOREIGN_WORDS = set(
    "der das und für fuer von mit im dem den des eine einer zur zum "
    "el los las del para por una con su y como "
    "le les du et pour dans une sur avec aux la de "
    "il della delle degli di per gli nel "
    "het een voor van "
    "os dos uma com não".split()
)


def needs_translation(text: str) -> bool:
    """Whether a name looks like it is not English"""
    if any(ch.isalpha() and ord(ch) > 0x7F for ch in text):
        return True
    words = re.findall(r"[a-z]+", text.lower())
    return len(words) >= 3 and sum(word in _FOREIGN_WORDS for word in words) >= 2


def _google_translate(text: str, proxies: Optional[dict] = None) -> str:
    """Translate to English; returns the text unchanged if it already is English"""
    response = requests.get(
        _TRANSLATE_URL,
        params={"client": "gtx", "sl": "auto", "tl": "en", "dt": "t", "q": text},
        timeout=_TRANSLATE_TIMEOUT,
        proxies=proxies,
    )
    response.raise_for_status()
    data = response.json()
    if data[2] == "en":
        return text
    return "".join(part[0] for part in data[0] if part[0])


def to_ascii(text: str) -> str:
    """Spell a name in plain ASCII letters, dropping emoji and invisible characters"""
    # Letters, their combining marks, digits and punctuation; not symbols or emoji
    text = "".join(
        ch for ch in text if ch.isascii() or unicodedata.category(ch)[0] in "LMNPZ"
    )
    text = re.sub(r'[\x00-\x1f\x7f/\\:*?"<>|]', "_", anyascii(text))
    return re.sub(r"\s+", " ", text).strip(" .")


@dataclass
class PostedFile:
    """What is needed to decide whether an image belongs to a file"""

    message_id: int
    stem: str = ""  # original name without extension; empty if this is not a file
    group: Optional[str] = None
    reply_to: Optional[int] = None
    source: Optional[str] = None
    posted: Optional[datetime] = None


def _describe(message) -> PostedFile:
    """Reduce a message to what matching needs"""
    stem = ""
    for kind in ("document", "audio", "video"):
        media = getattr(message, kind, None)
        name = getattr(media, "file_name", None) if media else None
        if name and not str(getattr(media, "mime_type", "")).startswith("image/"):
            stem = os.path.splitext(os.path.basename(os.path.normpath(name)))[0]
            break

    origin = getattr(message, "forward_origin", None)
    origin_chat = getattr(origin, "chat", None) or getattr(origin, "sender_chat", None)
    sender = (
        origin_chat
        or getattr(origin, "sender_user", None)
        or getattr(message, "from_user", None)
        or getattr(message, "sender_chat", None)
    )
    posted = getattr(origin, "date", None) or getattr(message, "date", None)
    return PostedFile(
        message_id=message.id,
        stem=stem,
        group=getattr(message, "media_group_id", None),
        reply_to=getattr(message, "reply_to_message_id", None),
        source=f"{getattr(sender, 'id', None)}/{getattr(message, 'message_thread_id', None)}",
        posted=posted if isinstance(posted, datetime) else None,
    )


def pick_companion(image: PostedFile, others: List[PostedFile]) -> Optional[PostedFile]:
    """Find the file an image belongs to: same album, then reply, then closest post"""
    files = [it for it in others if it.stem and it.message_id != image.message_id]

    def after_then_near(it: PostedFile):
        return (it.message_id < image.message_id, abs(it.message_id - image.message_id))

    if image.group:
        album = [it for it in files if it.group == image.group]
        if album:
            return min(album, key=after_then_near)

    for it in files:
        if image.message_id == it.reply_to or it.message_id == image.reply_to:
            return it

    def seconds(it: PostedFile) -> float:
        if not image.posted or not it.posted:
            return 0
        return abs((it.posted - image.posted).total_seconds())

    # Only the nearest file on each side: an image never skips past another file
    near = [
        it
        for it in files
        if it.source == image.source
        and abs(it.message_id - image.message_id) <= _NEAR_IDS
        and seconds(it) <= _NEAR_SECONDS
    ]
    sides = []
    later = [it for it in near if it.message_id > image.message_id]
    earlier = [it for it in near if it.message_id < image.message_id]
    if later:
        sides.append(min(later, key=lambda it: it.message_id))
    if earlier:
        sides.append(max(earlier, key=lambda it: it.message_id))
    if not sides:
        return None
    # Most channels post the image just before its file, so the later file wins ties
    return min(sides, key=lambda it: (seconds(it), it.message_id < image.message_id))


class FileNamer:
    """Decides file names and remembers them, so a name never changes later"""

    def __init__(
        self,
        db_path: str,
        english: bool = True,
        match_images: bool = True,
        proxies: Optional[dict] = None,
        translate: Optional[Callable[[str], str]] = None,
    ):
        self.english = english
        self.match_images = match_images
        self._translate = translate or (lambda text: _google_translate(text, proxies))
        self._pause_until = 0.0
        self._lock = threading.Lock()
        self._executor = ThreadPoolExecutor(2, thread_name_prefix="file_naming")
        # (account, chat) -> message id -> description. The app deletes messages after
        # downloading them, so what was seen must be kept.
        self._seen: Dict[Tuple[str, str], Dict[int, PostedFile]] = {}
        self._scanned: Dict[Tuple[str, str], Set[int]] = {}
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS names (
                account TEXT, chat_id TEXT, message_id INTEGER, name TEXT NOT NULL,
                PRIMARY KEY (account, chat_id, message_id)
            );
            CREATE TABLE IF NOT EXISTS translations (
                original TEXT PRIMARY KEY, english TEXT NOT NULL
            );
            """)

    def close(self):
        """Close the database"""
        self._executor.shutdown(wait=False, cancel_futures=True)
        with self._lock:
            self._conn.close()

    def saved_name(self, account: str, chat_id, message_id: int) -> Optional[str]:
        """The name already given to this message's file"""
        with self._lock:
            row = self._conn.execute(
                "SELECT name FROM names WHERE account=? AND chat_id=? AND message_id=?",
                (account, str(chat_id), message_id),
            ).fetchone()
        return row[0] if row else None

    def save_name(self, account: str, chat_id, message_id: int, name: str):
        """Remember the name given to this message's file"""
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO names VALUES (?, ?, ?, ?)",
                (account, str(chat_id), message_id, name),
            )

    async def english_name(self, text: Optional[str]) -> Optional[str]:
        """English version of a name without its extension"""
        if not self.english or not text:
            return text
        volume = _VOLUME_SUFFIX.search(text)
        suffix = volume.group(0) if volume else ""
        base = text[: len(text) - len(suffix)]
        if needs_translation(base):
            base = await self._translated(base)
        if not base.isascii():
            base = to_ascii(base) or "file"
        if len(base) > _MAX_STEM:
            base = base[:_MAX_STEM].strip(" .")
        return base + suffix

    async def _translated(self, text: str) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT english FROM translations WHERE original=?", (text,)
            ).fetchone()
        if row:
            return row[0]
        if time.monotonic() < self._pause_until:
            return text
        try:
            english = await asyncio.get_running_loop().run_in_executor(
                self._executor, self._translate, re.sub(r"[_+]+", " ", text).strip()
            )
        except Exception as e:
            self._pause_until = time.monotonic() + _TRANSLATE_PAUSE
            logger.warning(
                "File name translation failed, spelling names in Latin letters "
                f"for {_TRANSLATE_PAUSE // 60} minutes: {e.__class__.__name__}"
            )
            return text
        if not english or not english.strip():
            return text
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO translations VALUES (?, ?)", (text, english)
            )
        return english

    def remember(self, account: str, chat_id, message):
        """Note a message, so images near it can still be matched after it is deleted"""
        seen = self._seen.setdefault((account, str(chat_id)), {})
        seen[message.id] = _describe(message)
        if len(seen) > 5000:
            for old in sorted(seen)[:1000]:
                del seen[old]

    async def find_companion(
        self, client, account: str, chat_id, message
    ) -> Optional[PostedFile]:
        """Find the file this image was posted with"""
        if not self.match_images:
            return None
        key = (account, str(chat_id))
        self.remember(account, chat_id, message)
        seen = self._seen[key]
        scanned = self._scanned.setdefault(key, set())
        window = range(max(1, message.id - _NEAR_IDS), message.id + _NEAR_IDS + 1)
        if any(it not in seen and it not in scanned for it in window):
            # Look further ahead than needed, so a run of images costs one request
            ids = list(range(window.start, message.id + 90))
            if account == "bot" and message.id + 1 not in seen:
                # Forwarded posts arrive one message at a time; let the file arrive
                await asyncio.sleep(2)
            try:
                found = [
                    it
                    for it in await client.get_messages(
                        chat_id=chat_id, message_ids=ids
                    )
                    if it
                    and not getattr(it, "empty", False)
                    # In private chats Telegram looks up ids across all chats
                    and it.chat.id == message.chat.id
                ]
            except Exception as e:
                logger.debug(f"Could not look up posts near message {message.id}: {e}")
                found = []
            for it in found:
                self.remember(account, chat_id, it)
            # Ids above the newest message may still be used later
            newest = max((it.id for it in found), default=0)
            scanned.update(it for it in ids if it < newest)
        return pick_companion(
            _describe(message), [seen[it] for it in window if it in seen]
        )


def without_volume(stem: str) -> str:
    """Drop the archive volume ending from a name"""
    return _VOLUME_SUFFIX.sub("", stem) or stem
