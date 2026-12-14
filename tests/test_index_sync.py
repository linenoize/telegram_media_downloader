"""Tests for the resumable index sync, hidden links and /search_mega"""

import inspect
import os
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

from pyrogram.enums import ChatType, MessageEntityType, MessagesFilter
from pyrogram.errors import FloodWait

from module.search import (
    add_search_handler,
    find_mega_links,
    parse_arguments,
    search_mega_links,
)
from search import indexer
from search.commands import _download_target
from search.database import IndexedMessage, SearchDatabase

CHANNEL = -1001234567890
_EMPTY_FIELDS = (
    "caption entities caption_entities reply_markup photo document audio video voice "
    "video_note animation from_user sender_chat"
).split()


def _message(message_id, text="", **kwargs):
    fields = dict.fromkeys(_EMPTY_FIELDS)
    fields.update(
        id=message_id,
        text=text,
        date=datetime(2026, 1, 1),
        empty=False,
        chat=SimpleNamespace(id=CHANNEL, title="Channel", first_name=None),
    )
    return SimpleNamespace(**{**fields, **kwargs})


def _hidden_link(url):
    return [SimpleNamespace(type=MessageEntityType.TEXT_LINK, url=url)]


def _old_row(text):
    return IndexedMessage(7, CHANNEL, "C", text, "", "text", "", "")


async def _aiter(items):
    for item in items:
        yield item


class FakeClient:
    """A channel with numbered messages that can fail once while being read"""

    def __init__(self, newest, fail_at=None, error=None):
        self.newest, self.fail_at, self.error = newest, fail_at, error
        self.read = []

    async def get_chat_history(self, _chat, limit=0, min_id=0, max_id=0):
        top = min(max_id or self.newest, self.newest)
        for count, message_id in enumerate(range(top, max(min_id, 1) - 1, -1)):
            if limit and count >= limit:
                return
            if message_id == self.fail_at:
                self.fail_at = None
                raise self.error
            if limit != 1:
                self.read.append(message_id)
            yield _message(message_id, f"text {message_id}")


class DatabaseTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = SearchDatabase(os.path.join(folder.name, "index.db"))
        self.db.initialize()
        self.addCleanup(self.db.close)

    def _indexed(self):
        return {r[0] for r in self.db.conn.execute("SELECT message_id FROM messages")}


class SyncTestCase(DatabaseTestCase):
    async def _sync(self, client, **kwargs):
        with mock.patch.object(indexer.asyncio, "sleep", mock.AsyncMock()) as sleep:
            await indexer.sync_channel_history(
                client, self.db, CHANNEL, "Channel", **kwargs
            )
        return sleep

    async def test_first_and_incremental_sync(self):
        await self._sync(FakeClient(450))
        self.assertEqual(self._indexed(), set(range(1, 451)))
        client = FakeClient(460)
        await self._sync(client)
        self.assertEqual(client.read, list(range(460, 450, -1)))
        self.assertEqual(self.db.get_sync_gaps(CHANNEL), [])

    async def test_interrupted_sync_leaves_no_hole(self):
        await self._sync(FakeClient(1000, fail_at=500, error=RuntimeError("lost")))
        self.assertNotIn(400, self._indexed())
        client = FakeClient(1010)
        await self._sync(client)
        self.assertEqual(self._indexed(), set(range(1, 1011)))
        # Saved progress is not read twice
        self.assertNotIn(900, client.read)

    async def test_short_rate_limit_is_waited_out(self):
        sleep = await self._sync(
            FakeClient(1000, fail_at=500, error=FloodWait(value=30))
        )
        self.assertIn(mock.call(30), sleep.call_args_list)
        self.assertEqual(self._indexed(), set(range(1, 1001)))

    async def test_long_rate_limit_continues_next_time(self):
        await self._sync(FakeClient(1000, fail_at=500, error=FloodWait(value=9999)))
        self.assertEqual(len(self.db.get_sync_gaps(CHANNEL)), 1)
        await self._sync(FakeClient(1000))
        self.assertEqual(self._indexed(), set(range(1, 1001)))

    async def test_limit_per_channel(self):
        await self._sync(FakeClient(1000), max_messages=300)
        self.assertEqual(self._indexed(), set(range(701, 1001)))
        self.assertEqual(self.db.get_sync_gaps(CHANNEL), [])

    async def test_reread_fills_old_holes(self):
        await self._sync(FakeClient(300))
        self.db.conn.execute("DELETE FROM messages WHERE message_id < 100")
        self.db.request_full_sync()
        await self._sync(FakeClient(300))
        self.assertEqual(self._indexed(), set(range(1, 301)))

    def test_which_chats_are_indexed(self):
        self.assertFalse(indexer.is_indexed_chat(ChatType.PRIVATE, {}))
        self.assertFalse(indexer.is_indexed_chat(ChatType.BOT, {}))
        self.assertTrue(indexer.is_indexed_chat(ChatType.FORUM, {}))
        self.assertFalse(
            indexer.is_indexed_chat(ChatType.GROUP, {"include_groups": False})
        )

    def test_quotes_in_a_search(self):
        self.db.insert_message(_old_row('the "big" book'))
        self.assertEqual(len(self.db.fts_search('"big" OR')), 1)


class MegaTestCase(DatabaseTestCase):
    def _bot(self, everywhere=(), in_chat=()):
        client = mock.Mock()
        client.search_global = mock.Mock(side_effect=lambda *a, **k: _aiter(everywhere))
        client.search_messages = mock.Mock(side_effect=lambda *a, **k: _aiter(in_chat))
        client.get_chat = mock.AsyncMock(return_value=SimpleNamespace(id=CHANNEL))
        return SimpleNamespace(client=client, app=SimpleNamespace(_search_db=self.db))

    async def _run(self, bot, command):
        status = mock.Mock()
        status.edit_text = mock.AsyncMock()
        client = mock.Mock()
        client.send_message = mock.AsyncMock(return_value=status)
        client.send_document = mock.AsyncMock()
        message = SimpleNamespace(text=command, from_user=SimpleNamespace(id=1))
        await search_mega_links(client, message, bot)
        return status.edit_text.call_args.args[0], client

    def test_links(self):
        self.assertEqual(
            find_mega_links(
                "get mega.nz/folder/a#b, or https://mega.co.nz/#!x!y.", "omega.nzx"
            ),
            ["https://mega.nz/folder/a#b", "https://mega.co.nz/#!x!y"],
        )

    def test_arguments(self):
        for command, expected in (
            ("/search_mega", (None, [])),
            ("/search_mega blender kit", (None, ["blender", "kit"])),
            ("/search_mega @chan x", ("chan", ["x"])),
            (f"/search_mega {CHANNEL}", (CHANNEL, [])),
            ("/search_mega https://t.me/c/1234567890/5", (CHANNEL, [])),
        ):
            self.assertEqual(parse_arguments(command), expected, command)

    async def test_hidden_link_is_found_in_the_index(self):
        message = _message(
            5, "Download here", entities=_hidden_link("https://mega.nz/file/abc#k")
        )
        self.db.insert_messages_batch(
            [indexer.extract_message_data(message, CHANNEL, "Channel")]
        )
        text, _ = await self._run(self._bot(), "/search_mega download")
        self.assertIn("https://mega.nz/file/abc#k", text)
        self.assertIn("https://t.me/c/1234567890/5", text)
        text, _ = await self._run(self._bot(), "/search_mega unrelated")
        self.assertIn("No mega links", text)

    async def test_link_in_text_indexed_by_an_older_version(self):
        self.db.insert_message(_old_row("https://mega.nz/file/old"))
        text, _ = await self._run(self._bot(), "/search_mega")
        self.assertIn("https://mega.nz/file/old", text)

    async def test_live_results_are_merged_and_indexed(self):
        bot = self._bot([_message(9, "new https://mega.nz/file/live <b>")])
        text, _ = await self._run(bot, "/search_mega")
        self.assertIn("1 mega links", text)
        self.assertIn("&lt;b&gt;", text)
        self.assertEqual(self._indexed(), {9})

    async def test_one_chat_also_reads_its_link_posts(self):
        hidden = _message(3, "here", entities=_hidden_link("https://mega.nz/file/z"))
        bot = self._bot([], [hidden])
        text, _ = await self._run(bot, "/search_mega @chan")
        self.assertIn("https://mega.nz/file/z", text)
        bot.client.search_global.assert_not_called()
        self.assertIn(
            MessagesFilter.URL,
            [c.kwargs.get("filter") for c in bot.client.search_messages.call_args_list],
        )

    async def test_telegram_failure_still_shows_indexed_links(self):
        self.db.insert_message(_old_row("https://mega.nz/file/old"))
        bot = self._bot()
        bot.client.search_global.side_effect = RuntimeError("offline")
        text, _ = await self._run(bot, "/search_mega")
        self.assertIn("https://mega.nz/file/old", text)
        self.assertIn("offline", text)

    async def test_long_list_is_sent_as_a_file(self):
        posts = [_message(i, f"https://mega.nz/file/{i}") for i in range(1, 41)]
        text, client = await self._run(self._bot(posts), "/search_mega")
        self.assertIn("40 mega links", text)
        listing = client.send_document.call_args.args[1].getvalue().decode()
        self.assertEqual(listing.count("https://mega.nz/file/"), 40)

    def test_handler_is_a_coroutine_function(self):
        """Kurigram never awaits the result of anything else"""
        bot = mock.Mock(allowed_user_ids=[1])
        add_search_handler(bot)
        handler = bot.bot.add_handler.call_args.args[0]
        self.assertTrue(inspect.iscoroutinefunction(handler.callback))


class SearchDownloadNameTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_target_name(self):
        namer = mock.Mock(english_name=mock.AsyncMock(return_value="Shelf"))
        document = SimpleNamespace(file_name="Полка.zip")
        self.assertEqual(
            await _download_target("d", _message(1, document=document), namer),
            os.path.join("d", "Shelf.zip"),
        )
        self.assertEqual(
            await _download_target("d", _message(1), namer), os.path.join("d", "")
        )
