"""Rewrite pyrogram.get_chat_history"""

import asyncio
import logging
from datetime import datetime
from typing import AsyncGenerator, Optional, Union

import pyrogram

# pylint: disable = W0611
from pyrogram import raw, types, utils

logger = logging.getLogger(__name__)

# Retry config for connection timeouts (e.g. after indexer or flaky network)
CONNECTION_RETRY_MAX_ATTEMPTS = 5
CONNECTION_RETRY_BASE_DELAY = 10
CONNECTION_RETRY_MAX_DELAY = 120


async def get_chunk_v2(
    *,
    client: pyrogram.Client,
    chat_id: Union[int, str],
    limit: int = 0,
    offset: int = 0,
    max_id: int = 0,
    from_message_id: int = 0,
    from_date: datetime = utils.zero_datetime(),
    reverse: bool = False
):
    """get chunk, with retries on connection/timeout errors."""
    from_message_id = from_message_id or (1 if reverse else 0)
    req = raw.functions.messages.GetHistory(
        peer=await client.resolve_peer(chat_id),
        offset_id=from_message_id,
        offset_date=utils.datetime_to_timestamp(from_date),
        add_offset=offset * (-1 if reverse else 1) - (limit if reverse else 0),
        limit=limit,
        max_id=max_id,
        min_id=0,
        hash=0,
    )
    last_error = None
    for attempt in range(CONNECTION_RETRY_MAX_ATTEMPTS):
        try:
            result = await client.invoke(req, sleep_threshold=60)
            messages = await utils.parse_messages(client, result, replies=0)
            if reverse:
                messages.reverse()
            return messages
        except (OSError, ConnectionError, asyncio.TimeoutError) as e:
            last_error = e
            if attempt < CONNECTION_RETRY_MAX_ATTEMPTS - 1:
                delay = min(
                    CONNECTION_RETRY_BASE_DELAY * (2 ** attempt),
                    CONNECTION_RETRY_MAX_DELAY,
                )
                logger.warning(
                    "Connection error fetching history (attempt %d/%d): %s. "
                    "Retrying in %ds...",
                    attempt + 1,
                    CONNECTION_RETRY_MAX_ATTEMPTS,
                    e,
                    delay,
                )
                await asyncio.sleep(delay)
            else:
                logger.error(
                    "Connection failed after %d attempts: %s",
                    CONNECTION_RETRY_MAX_ATTEMPTS,
                    e,
                )
    raise last_error if last_error is not None else RuntimeError(
        "Connection failed after retries"
    )


# pylint: disable = C0301
async def get_chat_history_v2(
    self: pyrogram.Client,
    chat_id: Union[int, str],
    limit: int = 0,
    max_id: int = 0,
    offset: int = 0,
    offset_id: int = 0,
    offset_date: datetime = utils.zero_datetime(),
    reverse: bool = False,
) -> Optional[AsyncGenerator["types.Message", None]]:
    """Get messages from a chat history."""
    current = 0
    total = limit or (1 << 31) - 1
    limit = min(100, total)

    while True:
        messages = await get_chunk_v2(
            client=self,
            chat_id=chat_id,
            limit=limit,
            offset=offset,
            max_id=max_id + 1 if max_id else 0,
            from_message_id=offset_id,
            from_date=offset_date,
            reverse=reverse,
        )

        if not messages:
            return

        offset_id = messages[-1].id + (1 if reverse else 0)

        for message in messages:
            yield message

            current += 1

            if current >= total:
                return
