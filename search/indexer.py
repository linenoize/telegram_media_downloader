"""Message indexer — syncs Telegram messages into the local search database."""

import asyncio
import logging
from typing import List, Optional

import pyrogram
from pyrogram.enums import ChatType
from pyrogram.errors import FloodWait, ChannelPrivate, ChatAdminRequired

from search.database import SearchDatabase, IndexedMessage

logger = logging.getLogger("search.indexer")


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

    if not text and not filename:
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
    )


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
    include_groups = search_config.get("include_groups", True)
    include_private = search_config.get("include_private", False)

    if search_channels:
        for ch in search_channels:
            try:
                entity = await client.get_chat(ch)
                ch_type = "channel"
                if entity.type in (ChatType.SUPERGROUP, ChatType.GROUP):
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
            ch_type = None

            if entity.type == ChatType.CHANNEL:
                ch_type = "channel"
            elif entity.type in (ChatType.SUPERGROUP, ChatType.GROUP):
                if include_groups:
                    ch_type = "group"
            elif entity.type == ChatType.PRIVATE:
                if include_private:
                    ch_type = "private"

            if ch_type is None:
                continue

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
    """Sync message history for a single channel into the database.

    Does incremental sync — starts from newest, stops at last_synced_message_id.
    Returns the number of new messages indexed.
    """
    last_synced_id = db.get_sync_state(channel_id)
    indexed_count = 0
    batch: List[IndexedMessage] = []
    batch_size = 200
    latest_msg_id = last_synced_id

    try:
        async for message in client.get_chat_history(channel_id, limit=max_messages):
            if message.id <= last_synced_id:
                break

            if message.empty:
                continue

            data = extract_message_data(message, channel_id, channel_title)
            if data:
                batch.append(data)

            if message.id > latest_msg_id:
                latest_msg_id = message.id

            if len(batch) >= batch_size:
                db.insert_messages_batch(batch)
                indexed_count += len(batch)
                batch = []
                logger.debug(
                    "Indexed %d messages from %s...", indexed_count, channel_title
                )
                if batch_delay > 0:
                    await asyncio.sleep(batch_delay)

        if batch:
            db.insert_messages_batch(batch)
            indexed_count += len(batch)

        if latest_msg_id > last_synced_id:
            db.update_sync_state(
                channel_id, channel_title, latest_msg_id, db.get_total_indexed()
            )

        logger.info("Synced %d new messages from '%s'", indexed_count, channel_title)

    except ChannelPrivate:
        logger.warning(
            "Cannot access private channel '%s' (ID: %d) — skipping",
            channel_title, channel_id,
        )
    except ChatAdminRequired:
        logger.warning(
            "Admin rights required for '%s' (ID: %d) — skipping",
            channel_title, channel_id,
        )
    except FloodWait as e:
        logger.warning(
            "Rate limited during sync of '%s'. Must wait %d seconds. "
            "Saving progress and continuing later.",
            channel_title, e.value,
        )
        if batch:
            db.insert_messages_batch(batch)
            indexed_count += len(batch)
        if latest_msg_id > last_synced_id:
            db.update_sync_state(
                channel_id, channel_title, latest_msg_id, db.get_total_indexed()
            )
        await asyncio.sleep(min(e.value, 60))
    except Exception as e:
        logger.error("Error syncing '%s': %s", channel_title, e, exc_info=True)

    return indexed_count


async def run_full_sync(
    client: pyrogram.Client,
    db: SearchDatabase,
    search_config: dict,
):
    """Run a full sync across all configured channels.

    Called on startup if search.index_on_startup is true.
    """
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
