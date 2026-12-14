"""Find mega.nz links in the user's chats: the /search_mega command"""

import asyncio
import html
import io
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple, Union

import pyrogram
from loguru import logger
from pyrogram import filters
from pyrogram.enums import MessagesFilter, ParseMode
from pyrogram.handlers import MessageHandler

from search.fuzzy_search import build_message_link
from search.indexer import extract_links, extract_message_data
from utils.format import extract_info_from_link

_MEGA_LINK = re.compile(
    r"(?:https?://)?(?:www\.)?mega(?:\.co)?\.nz/[^\s<>\"')\]]+", re.IGNORECASE
)
_HOSTS = ("mega.nz", "mega.co.nz")
# Messages to read from Telegram per request type
_LIVE_LIMIT = 1000
_SHOWN = 15
_USAGE = (
    "Usage: /search_mega [chat] [words]\n\n"
    "/search_mega - mega links in all your chats\n"
    "/search_mega blender - only posts that mention blender\n"
    "/search_mega @channel blender - only in that chat\n\n"
    "chat can be @name, a t.me link or a chat id."
)


@dataclass
class MegaResult:
    """One mega link and the message it was found in"""

    link: str
    channel_title: str
    text: str
    date: str
    message_link: str


def find_mega_links(*texts: str) -> List[str]:
    """Mega links in the texts, without duplicates"""
    links: Dict[str, None] = {}
    for text in texts:
        for link in _MEGA_LINK.findall(text or ""):
            link = link.rstrip(".,;:!*_`")
            if not link.lower().startswith("http"):
                link = f"https://{link}"
            links[link] = None
    return list(links)


def parse_arguments(text: str) -> Tuple[Union[int, str, None], List[str]]:
    """Split the command into an optional chat and the words to look for"""
    words = text.split()[1:]
    if not words:
        return None, []
    first = words[0]
    if re.fullmatch(r"-?\d{6,}", first):
        return int(first), words[1:]
    if first.startswith("@"):
        return first[1:], words[1:]
    if re.match(r"(https?://)?t\.me/", first):
        link = first if first.startswith("http") else f"https://{first}"
        return extract_info_from_link(link).group_id, words[1:]
    return None, words


def _matches(words: List[str], *texts: str) -> bool:
    haystack = " ".join(texts).lower()
    return all(word.lower() in haystack for word in words)


def _search_index(db, words: List[str], chat_id: Optional[int]) -> List[MegaResult]:
    """Links found in earlier syncs"""
    results = []
    for row in db.find_link_messages(_HOSTS, chat_id):
        if not _matches(words, row["text"], row["filename"], row["channel_title"]):
            continue
        for link in find_mega_links(row["text"], row["urls"]):
            results.append(
                MegaResult(
                    link,
                    row["channel_title"],
                    row["text"],
                    row["date"],
                    build_message_link(row["channel_id"], row["message_id"]),
                )
            )
    return results


async def _search_telegram(
    client: pyrogram.Client, db, words: List[str], chat_id: Optional[int]
) -> List[MegaResult]:
    """Ask Telegram, which also covers chats and messages that are not indexed"""
    results = []
    seen = set()

    async def collect(messages):
        async for message in messages:
            if not message.chat or (message.chat.id, message.id) in seen:
                continue
            seen.add((message.chat.id, message.id))
            text = message.text or message.caption or ""
            title = message.chat.title or message.chat.first_name or ""
            links = find_mega_links(text, *extract_links(message))
            if not links:
                continue
            if db and message.chat.title:
                data = extract_message_data(message, message.chat.id, title)
                if data:
                    db.insert_message(data)
            media = message.document or message.video or message.audio
            if not _matches(words, text, getattr(media, "file_name", "") or "", title):
                continue
            for link in links:
                results.append(
                    MegaResult(
                        link,
                        title,
                        text,
                        message.date.isoformat() if message.date else "",
                        build_message_link(message.chat.id, message.id),
                    )
                )

    for host in _HOSTS:
        if chat_id is None:
            await collect(client.search_global(host, limit=_LIVE_LIMIT))
        else:
            await collect(client.search_messages(chat_id, host, limit=_LIVE_LIMIT))
    if chat_id is not None:
        # Links behind words ("Download here") only turn up by reading link posts
        await collect(
            client.search_messages(
                chat_id, filter=MessagesFilter.URL, limit=_LIVE_LIMIT
            )
        )
    return results


def _merge(results: List[MegaResult]) -> List[MegaResult]:
    """One entry per link, newest post first"""
    newest: Dict[str, MegaResult] = {}
    for it in results:
        if it.link not in newest or it.date > newest[it.link].date:
            newest[it.link] = it
    return sorted(newest.values(), key=lambda it: it.date, reverse=True)


def _preview(text: str, length: int) -> str:
    text = " ".join(_MEGA_LINK.sub("", text).split())
    return text if len(text) <= length else text[: length - 3] + "..."


def format_mega_message(results: List[MegaResult], note: str = "") -> str:
    """The reply shown in Telegram"""
    lines = [f"<b>{len(results)} mega links found</b>"]
    if len(results) > _SHOWN:
        lines[0] += f" (newest {_SHOWN} shown, all in the attached file)"
    if note:
        lines.append(f"<i>{html.escape(note)}</i>")
    for i, it in enumerate(results[:_SHOWN], 1):
        lines.append(
            f"\n<b>{i}.</b> {html.escape(it.channel_title[:50])} | {it.date[:10]}\n"
            f"{html.escape(_preview(it.text, 80))}\n"
            f"{html.escape(it.link)}\n"
            f'<a href="{it.message_link}">Open post</a>'
        )
    return "\n".join(lines)


async def search_mega_links(client: pyrogram.Client, message, bot):
    """Handle /search_mega [chat] [words]"""
    user_id = message.from_user.id
    chat, words = parse_arguments(message.text)
    if words and words[0] in ("help", "?"):
        await client.send_message(user_id, _USAGE)
        return

    status = await client.send_message(user_id, "Searching for mega links...")
    db = getattr(bot.app, "_search_db", None)
    notes = []
    try:
        chat_id = None
        if chat is not None:
            chat_id = (await bot.client.get_chat(chat)).id

        results: List[MegaResult] = []
        if db:
            results += await asyncio.to_thread(_search_index, db, words, chat_id)
        try:
            results += await _search_telegram(bot.client, db, words, chat_id)
        except Exception as e:
            logger.warning(f"Live mega search failed: {e}")
            notes.append(f"Telegram search failed, showing indexed posts only: {e}")

        results = _merge(results)
        if not results:
            await status.edit_text("\n".join(["No mega links found.", *notes]))
            return

        await status.edit_text(
            format_mega_message(results, " ".join(notes))[:4096],
            parse_mode=ParseMode.HTML,
            link_preview_options=pyrogram.types.LinkPreviewOptions(is_disabled=True),
        )
        if len(results) > _SHOWN:
            listing = io.BytesIO(
                "\n\n".join(
                    f"{it.link}\n{it.date[:10]} | {it.channel_title}\n"
                    f"{_preview(it.text, 300)}\n{it.message_link}"
                    for it in results
                ).encode("utf-8")
            )
            listing.name = "mega_links.txt"
            await client.send_document(user_id, listing)
    except Exception as e:
        logger.exception(f"/search_mega failed: {e}")
        await status.edit_text(f"Search failed: {e}"[:4096])


def add_search_handler(bot):
    """Register /search_mega"""

    # Must be a coroutine function: Kurigram runs anything else in a thread and
    # never awaits the result, which is why this command used to do nothing
    async def handle(client, message):
        await search_mega_links(client, message, bot)

    bot.bot.add_handler(
        MessageHandler(
            handle,
            filters=filters.command(["search_mega"])
            & filters.user(bot.allowed_user_ids),
        )
    )
