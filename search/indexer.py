"""Message indexer — syncs Telegram messages into the local search database."""

import asyncio
import logging
import re
from typing import List, Optional

import pyrogram
from pyrogram.enums import ChatType, MessageEntityType
from pyrogram.errors import FloodWait, ChannelPrivate, ChatAdminRequired

from search.database import SearchDatabase, IndexedMessage

logger = logging.getLogger("search.indexer")


_URL = re.compile(r"https?://[^\s<>\"')\]]+", re.IGNORECASE)
_TELEGRAM_LINK = re.compile(
    r"https?://(?:www\.)?(?:t\.me|telegram\.(?:me|dog|org))(?:/|$)", re.IGNORECASE
)
# Longest rate limit to sit out; after a longer one the next sync continues
_MAX_FLOOD_WAIT = 900
_sync_lock = asyncio.Lock()


def extract_links(message: pyrogram.types.Message) -> List[str]:
    """Links in a message, including those behind words and buttons.

    Links to Telegram itself are left out.
    """
    links = _URL.findall(message.text or message.caption or "")
    for entity in message.entities or message.caption_entities or []:
        if entity.type == MessageEntityType.TEXT_LINK and entity.url:
            links.append(entity.url)
    for row in getattr(message.reply_markup, "inline_keyboard", None) or []:
        links.extend(button.url for button in row if getattr(button, "url", None))
    return [
        link for link in dict.fromkeys(links) if not _TELEGRAM_LINK.match(link)
    ]


def extract_message_data(
    message: pyrogram.types.Message,
    channel_id: int,
    channel_title: str,
) -> Optional[IndexedMessage]:
    """Extract searchable data from a Pyrogram Message object.

    Extracts text, caption, filename, media type, date, and sender name.
    Returns None if the message has no searchable content.
    """
    text = ""
    filename = ""
    media_type = "text"

    if message.text:
        text = message.text
    elif message.caption:
        text = message.caption

    if message.photo:
        media_type = "photo"
    elif message.document:
        media_type = "document"
        if message.document.file_name:
            filename = message.document.file_name
    elif message.audio:
        media_type = "audio"
        if message.audio.file_name:
            filename = message.audio.file_name
    elif message.video:
        media_type = "video"
        if message.video.file_name:
            filename = message.video.file_name
    elif message.voice:
        media_type = "voice"
    elif message.video_note:
        media_type = "video_note"
    elif message.animation:
        media_type = "animation"
        if message.animation.file_name:
            filename = message.animation.file_name

    links = extract_links(message)
    if not text and not filename and not links:
        return None

    combined_text = text
    if filename and filename not in text:
        combined_text = f"{text} {filename}".strip()

    sender_name = ""
    if message.from_user:
        first = message.from_user.first_name or ""
        last = message.from_user.last_name or ""
        sender_name = f"{first} {last}".strip()
    elif message.sender_chat:
        sender_name = message.sender_chat.title or ""

    msg_date = ""
    if message.date:
        msg_date = message.date.isoformat()

    return IndexedMessage(
        message_id=message.id,
        channel_id=channel_id,
        channel_title=channel_title,
        text=combined_text,
        filename=filename,
        media_type=media_type,
        date=msg_date,
        sender_name=sender_name,
        links=links,
    )


def is_indexed_chat(chat_type: ChatType, search_config: dict) -> bool:
    """Whether the configuration includes this kind of chat"""
    if chat_type == ChatType.CHANNEL:
        return True
    if chat_type in (ChatType.SUPERGROUP, ChatType.GROUP, ChatType.FORUM):
        return search_config.get("include_groups", True)
    if chat_type == ChatType.PRIVATE:
        return search_config.get("include_private", False)
    return False


async def get_channels_to_index(
    client: pyrogram.Client,
    search_config: dict,
) -> List[dict]:
    """Get list of channels/chats to index based on config.

    Returns list of dicts with 'id', 'title', 'type' keys.
    """
    channels = []
    search_channels = search_config.get("search_channels", [])
    exclude_channels = search_config.get("exclude_channels", [])

    if search_channels:
        for ch in search_channels:
            try:
                entity = await client.get_chat(ch)
                ch_type = "channel"
                if entity.type in (
                    ChatType.SUPERGROUP, ChatType.GROUP, ChatType.FORUM
                ):
                    ch_type = "group"
                elif entity.type == ChatType.PRIVATE:
                    ch_type = "private"
                title = (
                    entity.title
                    or f"{entity.first_name or ''} {entity.last_name or ''}".strip()
                    or str(entity.id)
                )
                channels.append({"id": entity.id, "title": title, "type": ch_type})
            except Exception as e:
                logger.warning("Could not resolve channel %s: %s", ch, e)
    else:
        async for dialog in client.get_dialogs():
            entity = dialog.chat
            if not is_indexed_chat(entity.type, search_config):
                continue
            ch_type = {
                ChatType.CHANNEL: "channel", ChatType.PRIVATE: "private"
            }.get(entity.type, "group")

            ch_id = entity.id
            ch_title = entity.title or entity.first_name or str(ch_id)

            if ch_id in exclude_channels or ch_title in exclude_channels:
                continue

            channels.append({"id": ch_id, "title": ch_title, "type": ch_type})

    logger.info("Found %d channels/chats to index", len(channels))
    return channels


async def sync_channel_history(
    client: pyrogram.Client,
    db: SearchDatabase,
    channel_id: int,
    channel_title: str,
    max_messages: int = 50000,
    batch_delay: float = 0.5,
) -> int:
    """Read the messages of a channel that are not in the database yet.

    Progress is saved with every batch, so an interrupted sync continues where it
    stopped. Reads at most max_messages per call and channel; what is older than that
    is left out. Returns the number of messages indexed.
    """
    indexed_count = 0
    remaining = max_messages
    waits = 0

    while True:
        try:
            newest_id = 0
            async for message in client.get_chat_history(channel_id, limit=1):
                newest_id = message.id
            db.start_sync(channel_id, channel_title, newest_id)

            for gap_low, gap_high in db.get_sync_gaps(channel_id):
                if remaining > 0:
                    read, indexed = 0, 0
                    async for read, indexed in _read_gap(
                        client, db, channel_id, channel_title,
                        gap_low, gap_high, remaining, batch_delay,
                    ):
                        indexed_count += indexed
                        remaining -= read
                # Read to the end, or down to the configured limit
                db.shrink_sync_gap(channel_id, gap_low, gap_low)

            logger.info(
                "Synced %d messages from '%s'", indexed_count, channel_title
            )
            return indexed_count

        except ChannelPrivate:
            logger.warning(
                "Cannot access private channel '%s' (ID: %d) — skipping",
                channel_title, channel_id,
            )
            return indexed_count
        except ChatAdminRequired:
            logger.warning(
                "Admin rights required for '%s' (ID: %d) — skipping",
                channel_title, channel_id,
            )
            return indexed_count
        except FloodWait as e:
            waits += 1
            if e.value > _MAX_FLOOD_WAIT or waits > 5:
                logger.warning(
                    "Rate limited on '%s' for %d seconds. "
                    "The next sync continues from here.", channel_title, e.value,
                )
                return indexed_count
            logger.info(
                "Rate limited on '%s', waiting %d seconds", channel_title, e.value
            )
            await asyncio.sleep(e.value)
        except Exception as e:
            logger.error(
                "Error syncing '%s', the next sync continues from here: %s",
                channel_title, e, exc_info=True,
            )
            return indexed_count


async def _read_gap(
    client, db, channel_id, channel_title, gap_low, gap_high, limit, batch_delay
):
    """Index the messages between two ids, newest first.

    Yields (messages read, messages indexed) after each saved batch.
    """
    batch: List[IndexedMessage] = []
    read = 0
    last_id = gap_high

    def save():
        if batch:
            db.insert_messages_batch(batch)
        db.shrink_sync_gap(channel_id, gap_low, max(last_id, gap_low + 2))
        return read, len(batch)

    async for message in client.get_chat_history(
        channel_id, limit=limit, max_id=gap_high - 1, min_id=gap_low + 1
    ):
        if message.id <= gap_low:
            break
        read += 1
        last_id = message.id
        if not message.empty:
            data = extract_message_data(message, channel_id, channel_title)
            if data:
                batch.append(data)
        if read >= 200:
            yield save()
            batch, read = [], 0
            if batch_delay > 0:
                await asyncio.sleep(batch_delay)
    if read:
        yield save()


async def run_full_sync(
    client: pyrogram.Client,
    db: SearchDatabase,
    search_config: dict,
    reread: bool = False,
) -> bool:
    """Run a full sync across all configured channels.

    Called on startup if search.index_on_startup is true. With reread, known channels
    are read again from the start, which fills holes left by older versions.
    Returns False if a sync is already running.
    """
    if _sync_lock.locked():
        return False
    async with _sync_lock:
        if reread:
            db.request_full_sync()
        await _sync_all_channels(client, db, search_config)
    return True


async def _sync_all_channels(
    client: pyrogram.Client, db: SearchDatabase, search_config: dict
):
    channels = await get_channels_to_index(client, search_config)

    total_indexed = 0
    max_history = search_config.get("max_history_per_channel", 50000)
    batch_delay = search_config.get("sync_batch_delay", 0.5)

    for ch in channels:
        count = await sync_channel_history(
            client, db, ch["id"], ch["title"],
            max_messages=max_history,
            batch_delay=batch_delay,
        )
        total_indexed += count

    total_in_db = db.get_total_indexed()
    logger.info(
        "Sync complete. %d new messages indexed. Total in database: %d",
        total_indexed, total_in_db,
    )
