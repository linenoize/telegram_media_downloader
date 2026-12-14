"""Telegram command handlers for fuzzy search (Pyrogram/Kurigram)."""

import asyncio
import logging
import os
import tempfile
from datetime import datetime
from typing import Dict, List, Optional, Union

import pyrogram
from pyrogram import filters
from pyrogram.handlers import CallbackQueryHandler, MessageHandler
from pyrogram.errors import FloodWait
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from loguru import logger as loguru_logger

from search.database import SearchDatabase
from search.fuzzy_search import fuzzy_search, format_results_message, SearchResult
from search.indexer import extract_message_data, is_indexed_chat
from utils.format import truncate_filename, validate_title

logger = logging.getLogger("search.commands")

# In-memory store for active search sessions: {results_msg_id: [SearchResult, ...]}
_active_searches: Dict[int, List[SearchResult]] = {}
# Store query strings for export file naming: {results_msg_id: query}
_active_queries: Dict[str, List[SearchResult]] = {}


def _format_size(size_bytes: int) -> str:
    """Format file size in human-readable form."""
    for unit in ["B", "KB", "MB", "GB"]:
        if size_bytes < 1024:
            return f"{size_bytes:.1f} {unit}"
        size_bytes /= 1024
    return f"{size_bytes:.1f} TB"


def _generate_export_text(results: List[SearchResult], query: str) -> str:
    """Generate a plain-text export of search results."""
    lines = [f"Search results for: {query}\n"]

    for i, r in enumerate(results, 1):
        date_str = ""
        if r.date:
            try:
                dt = datetime.fromisoformat(r.date)
                date_str = f" | {dt.strftime('%b %d, %Y')}"
            except (ValueError, TypeError):
                pass

        lines.append(f"{i}. [{r.score}%] {r.channel_title}{date_str}")

        if r.filename:
            lines.append(f"   File: {r.filename}")
        else:
            lines.append("   No file available")

        has_media = r.media_type and r.media_type != "text"
        if has_media:
            lines.append(f"   /download {r.message_link}")
        else:
            lines.append(f"   Link: {r.message_link}")

        if r.text:
            preview = r.text.replace("\n", " ").strip()
            if len(preview) > 200:
                preview = preview[:197] + "..."
            label = "Preview" if has_media else "Message"
            lines.append(f"   {label}: {preview}")

        lines.append("")

    return "\n".join(lines)


async def _download_target(
    directory: str, message: pyrogram.types.Message, file_namer=None
) -> str:
    """Where to save a search result, with an English name if enabled"""
    media = message.document or message.video or message.audio or message.animation
    name = getattr(media, "file_name", None) or ""
    if name:
        stem, suffix = os.path.splitext(os.path.basename(os.path.normpath(name)))
        if file_namer:
            stem = await file_namer.english_name(stem)
        name = truncate_filename(validate_title(stem + suffix))
    # A trailing separator lets Kurigram choose the name
    return os.path.join(directory, name)


def register_search_handlers(
    bot_client: Optional[pyrogram.Client],
    user_client: pyrogram.Client,
    db: SearchDatabase,
    search_config: dict,
    allowed_user_ids: list,
    download_directory: Optional[str] = None,
    translator=None,
    file_namer=None,
):
    """Register all search-related event handlers.

    Registers:
    - /search, /searchstatus, /searchsync on the bot client
    - Download selection handler (reply with number) on the bot client
    - Download All callback handler on the bot client
    - Real-time message indexing on the user client

    Args:
        bot_client: Bot pyrogram.Client (may be None if no bot token)
        user_client: User pyrogram.Client (HookClient)
        db: Initialized SearchDatabase instance
        search_config: The 'search' section of config.yaml
        allowed_user_ids: List of authorized user IDs
        download_directory: Base path for downloaded files
    """
    threshold = search_config.get("fuzzy_threshold", 65)
    max_results = search_config.get("max_results", 10)

    # ── Bot command: /search <query> [--here] ──
    async def handle_search(client: pyrogram.Client, message: pyrogram.types.Message):
        args = message.text.split(maxsplit=1)
        if len(args) < 2:
            await client.send_message(
                message.from_user.id,
                "Usage: /search <query> [--here]\n"
                "Example: /search tolkien hobbit\n"
                "Use --here to include the current chat in results.",
            )
            return

        raw_query = args[1].strip()

        # Parse --here flag
        include_here = False
        if "--here" in raw_query:
            include_here = True
            raw_query = raw_query.replace("--here", "").strip()

        if not raw_query:
            await client.send_message(
                message.from_user.id,
                "Please provide a search query after /search.",
            )
            return

        query = raw_query
        command_chat_id = message.chat.id
        exclude_chat_id = None if include_here else command_chat_id

        # Expand query with translations if translator is available
        query_variants = None
        if translator:
            try:
                query_variants = translator.expand_query(query)
            except Exception:
                logger.debug("Query translation failed, using original", exc_info=True)

        status_msg = await client.send_message(
            message.from_user.id,
            "Searching...",
            reply_parameters=pyrogram.types.ReplyParameters(message_id=message.id),
        )

        try:
            results = fuzzy_search(
                db,
                query,
                threshold=threshold,
                max_results=max_results,
                exclude_chat_id=exclude_chat_id,
                query_variants=query_variants,
            )

            # Build inline keyboard for Download All when there are media results
            reply_markup = None
            media_count = sum(
                1 for r in results if r.media_type and r.media_type != "text"
            )
            if media_count > 1:
                callback_key = f"search_dl_all:{status_msg.chat.id}:{status_msg.id}"
                reply_markup = InlineKeyboardMarkup([
                    [InlineKeyboardButton(
                        f"Download All ({media_count} files)",
                        callback_data=callback_key,
                    )]
                ])

            message_text = format_results_message(results, query)

            # Add translation note if translations were used
            if (query_variants and query_variants.translated_languages
                    and results):
                langs = ", ".join(query_variants.translated_languages)
                message_text = message_text.replace(
                    f"<i>{query}</i>",
                    f"<i>{query}</i>\nAlso searched in: {langs}",
                    1,
                )

            # Send results (with possible file export for large sets)
            if len(results) > 5:
                # Generate and send export file
                export_text = _generate_export_text(results, query)
                export_path = os.path.join(
                    tempfile.gettempdir(),
                    f"search_{query[:30].replace(' ', '_')}.txt",
                )
                try:
                    with open(export_path, "w", encoding="utf-8") as f:
                        f.write(export_text)

                    await client.send_document(
                        message.from_user.id,
                        export_path,
                        caption=f"Full results for: {query} ({len(results)} results)",
                    )
                finally:
                    if os.path.exists(export_path):
                        os.remove(export_path)

            try:
                await status_msg.edit_text(
                    message_text,
                    parse_mode=pyrogram.enums.ParseMode.HTML,
                    link_preview_options=pyrogram.types.LinkPreviewOptions(is_disabled=True),
                    reply_markup=reply_markup,
                )
            except Exception as edit_err:
                if "MESSAGE_TOO_LONG" in str(edit_err).upper():
                    partial = results[:5]
                    partial_text = format_results_message(partial, query)
                    partial_text += (
                        f"\n\n<i>Showing 5 of {len(results)} results. "
                        f"Use a more specific query to narrow down.</i>"
                    )
                    await status_msg.edit_text(
                        partial_text,
                        parse_mode=pyrogram.enums.ParseMode.HTML,
                        link_preview_options=pyrogram.types.LinkPreviewOptions(is_disabled=True),
                        reply_markup=reply_markup,
                    )
                else:
                    raise

            if results:
                _active_searches[status_msg.id] = results
                _active_queries[
                    f"{status_msg.chat.id}:{status_msg.id}"
                ] = results
                # Keep only the last 20 search sessions
                if len(_active_searches) > 20:
                    oldest = sorted(_active_searches.keys())[:-20]
                    for k in oldest:
                        del _active_searches[k]
                if len(_active_queries) > 20:
                    oldest_q = sorted(_active_queries.keys())[:-20]
                    for k in oldest_q:
                        del _active_queries[k]

        except Exception as e:
            logger.error("Search error: %s", e, exc_info=True)
            await status_msg.edit_text(f"Search error: {str(e)[:200]}")

    # ── Callback handler: Download All ──
    async def handle_download_all(
        client: pyrogram.Client, callback_query: pyrogram.types.CallbackQuery
    ):
        data = callback_query.data  # "search_dl_all:{chat_id}:{msg_id}"
        parts = data.split(":")
        if len(parts) != 3:
            await callback_query.answer("Invalid callback data.")
            return

        lookup_key = f"{parts[1]}:{parts[2]}"
        results = _active_queries.get(lookup_key)
        if not results:
            await callback_query.answer("Search session expired. Run /search again.")
            return

        media_results = [
            r for r in results if r.media_type and r.media_type != "text"
        ]
        if not media_results:
            await callback_query.answer("No downloadable media in these results.")
            return

        await callback_query.answer(f"Downloading {len(media_results)} files...")

        status = await client.send_message(
            callback_query.from_user.id,
            f"Starting download of {len(media_results)} files...",
        )

        base_dir = download_directory or os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "..", "downloads"
        )
        downloaded = 0
        failed = 0

        for i, result in enumerate(media_results, 1):
            try:
                original_msg = await user_client.get_messages(
                    result.channel_id, result.message_id
                )
                if isinstance(original_msg, list):
                    original_msg = original_msg[0] if original_msg else None

                if not original_msg or original_msg.empty:
                    failed += 1
                    continue

                has_media = any([
                    original_msg.document, original_msg.photo, original_msg.video,
                    original_msg.audio, original_msg.voice, original_msg.video_note,
                    original_msg.animation,
                ])
                if not has_media:
                    failed += 1
                    continue

                download_path = os.path.join(base_dir, result.media_type)
                os.makedirs(download_path, exist_ok=True)

                file_path = await user_client.download_media(
                    original_msg,
                    file_name=await _download_target(
                        download_path, original_msg, file_namer
                    ),
                )

                if file_path:
                    downloaded += 1
                else:
                    failed += 1

                # Update progress every 3 files or on last file
                if i % 3 == 0 or i == len(media_results):
                    try:
                        await status.edit_text(
                            f"Downloading... {i}/{len(media_results)}\n"
                            f"Done: {downloaded} | Failed: {failed}"
                        )
                    except Exception:
                        pass

            except FloodWait as e:
                await asyncio.sleep(e.value)
                failed += 1
            except Exception as e:
                logger.error("Download All error for msg %d: %s", result.message_id, e)
                failed += 1

        await status.edit_text(
            f"Download complete.\n"
            f"Downloaded: <b>{downloaded}</b> | Failed: <b>{failed}</b>\n"
            f"Saved to: <code>{base_dir}</code>",
            parse_mode=pyrogram.enums.ParseMode.HTML,
        )

    # ── Bot handler: reply with a number to download ──
    async def handle_download_selection(
        client: pyrogram.Client, message: pyrogram.types.Message
    ):
        if not message.reply_to_message:
            return

        reply_msg = message.reply_to_message
        search_results = _active_searches.get(reply_msg.id)
        if search_results is None:
            return

        try:
            selection = int(message.text.strip())
        except (ValueError, TypeError):
            return

        if selection < 1 or selection > len(search_results):
            await client.send_message(
                message.from_user.id,
                f"Invalid selection. Choose 1-{len(search_results)}.",
                reply_parameters=pyrogram.types.ReplyParameters(
                    message_id=message.id
                ),
            )
            return

        result = search_results[selection - 1]
        status = await client.send_message(
            message.from_user.id,
            f"Downloading from <b>{result.channel_title}</b>...",
            parse_mode=pyrogram.enums.ParseMode.HTML,
            reply_parameters=pyrogram.types.ReplyParameters(message_id=message.id),
        )

        try:
            original_msg = await user_client.get_messages(
                result.channel_id, result.message_id
            )
            if isinstance(original_msg, list):
                original_msg = original_msg[0] if original_msg else None

            if not original_msg or original_msg.empty:
                await status.edit_text(
                    "Message not found. It may have been deleted."
                )
                return

            has_media = any([
                original_msg.document, original_msg.photo, original_msg.video,
                original_msg.audio, original_msg.voice, original_msg.video_note,
                original_msg.animation,
            ])

            if not has_media:
                await status.edit_text(
                    f"This is a text message — no media to download.\n\n"
                    f'<a href="{result.message_link}">Jump to message</a>',
                    parse_mode=pyrogram.enums.ParseMode.HTML,
                    link_preview_options=pyrogram.types.LinkPreviewOptions(is_disabled=True),
                )
                return

            base_dir = download_directory or os.path.join(
                os.path.dirname(os.path.abspath(__file__)), "..", "downloads"
            )
            download_path = os.path.join(base_dir, result.media_type)
            os.makedirs(download_path, exist_ok=True)

            file_path = await user_client.download_media(
                original_msg,
                    file_name=await _download_target(
                        download_path, original_msg, file_namer
                    ),
            )

            if file_path:
                file_name = os.path.basename(file_path)
                file_size = os.path.getsize(file_path)
                size_str = _format_size(file_size)
                await status.edit_text(
                    f"Downloaded: <code>{file_name}</code> ({size_str})\n"
                    f"Saved to: <code>{file_path}</code>\n"
                    f'<a href="{result.message_link}">Jump to original</a>',
                    parse_mode=pyrogram.enums.ParseMode.HTML,
                    link_preview_options=pyrogram.types.LinkPreviewOptions(is_disabled=True),
                )
            else:
                await status.edit_text(
                    "Download failed — file may be unavailable."
                )

        except FloodWait as e:
            await status.edit_text(
                f"Rate limited. Try again in {e.value} seconds."
            )
        except Exception as e:
            logger.error("Download error: %s", e, exc_info=True)
            await status.edit_text(f"Download error: {str(e)[:200]}")

    # ── Bot command: /searchstatus ──
    async def handle_search_status(
        client: pyrogram.Client, message: pyrogram.types.Message
    ):
        total = db.get_total_indexed()
        await client.send_message(
            message.from_user.id,
            f"<b>Search Index Status</b>\n\n"
            f"Total indexed messages: <b>{total:,}</b>\n"
            f"Database: <code>{db.db_path}</code>\n"
            f"Active search sessions: {len(_active_searches)}",
            parse_mode=pyrogram.enums.ParseMode.HTML,
        )

    # ── Bot command: /searchsync ──
    async def handle_search_sync(
        client: pyrogram.Client, message: pyrogram.types.Message
    ):
        from search.indexer import run_full_sync

        reread = message.text.split()[1:] == ["full"]
        status = await client.send_message(
            message.from_user.id,
            "Reading all channels again. This can take hours; downloads go on."
            if reread
            else "Syncing new messages...\n(/searchsync full reads everything again "
            "to fill holes and find hidden links)",
            reply_parameters=pyrogram.types.ReplyParameters(message_id=message.id),
        )
        try:
            if not await run_full_sync(user_client, db, search_config, reread):
                await status.edit_text("A sync is already running.")
                return
            total = db.get_total_indexed()
            await status.edit_text(
                f"Sync complete. Total indexed: <b>{total:,}</b>",
                parse_mode=pyrogram.enums.ParseMode.HTML,
            )
        except Exception as e:
            await status.edit_text(f"Sync error: {str(e)[:200]}")

    # ── Real-time indexing of new messages ──
    async def handle_new_message_indexing(
        client: pyrogram.Client, message: pyrogram.types.Message
    ):
        if message.empty:
            return

        chat = message.chat
        if not chat:
            return

        if not is_indexed_chat(chat.type, search_config):
            return

        channel_id = chat.id
        channel_title = chat.title or str(channel_id)

        search_channels = search_config.get("search_channels", [])
        exclude_channels = search_config.get("exclude_channels", [])

        if exclude_channels and (
            channel_id in exclude_channels or channel_title in exclude_channels
        ):
            return

        if search_channels and (
            channel_id not in search_channels
            and channel_title not in search_channels
        ):
            return

        data = extract_message_data(message, channel_id, channel_title)
        if data:
            db.insert_message(data)

    # ── Register bot handlers ──
    if bot_client and allowed_user_ids:
        user_filter = filters.user(allowed_user_ids)

        bot_client.add_handler(
            MessageHandler(
                handle_search,
                filters=filters.command(["search"]) & user_filter,
            ),
            group=1,
        )
        bot_client.add_handler(
            MessageHandler(
                handle_download_selection,
                filters=filters.reply & filters.regex(r"^\d+$") & user_filter,
            ),
            group=1,
        )
        bot_client.add_handler(
            MessageHandler(
                handle_search_status,
                filters=filters.command(["searchstatus"]) & user_filter,
            ),
            group=1,
        )
        bot_client.add_handler(
            MessageHandler(
                handle_search_sync,
                filters=filters.command(["searchsync"]) & user_filter,
            ),
            group=1,
        )
        bot_client.add_handler(
            CallbackQueryHandler(
                handle_download_all,
                filters=filters.regex(r"^search_dl_all:"),
            ),
            group=1,
        )

    # Register real-time indexing on user client (separate handler group)
    user_client.add_handler(
        MessageHandler(handle_new_message_indexing), group=99
    )

    loguru_logger.info(
        "Search handlers registered. Use /search <query> via bot to search."
    )
