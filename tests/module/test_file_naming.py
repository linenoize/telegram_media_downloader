"""Tests for English file names and images named after their file"""

import os
import tempfile
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import media_downloader
from module.app import TaskNode
from module.file_naming import (
    FileNamer,
    PostedFile,
    _google_translate,
    needs_translation,
    pick_companion,
    to_ascii,
)

NOW = datetime(2026, 1, 1)


def _post(message_id, stem="", seconds=0, **kwargs):
    return PostedFile(
        message_id, stem, posted=NOW + timedelta(seconds=seconds), **kwargs
    )


def _message(message_id, file_name=None, **kwargs):
    document = file_name and SimpleNamespace(
        file_name=file_name, mime_type="application/zip"
    )
    defaults = {
        "id": message_id,
        "document": document,
        "date": NOW,
        "photo": None,
        "voice": None,
        "video_note": None,
        "caption": None,
        "media_group_id": None,
        "chat": SimpleNamespace(id=1),
    }
    return SimpleNamespace(**{**defaults, **kwargs})


def _photo(message_id):
    return _message(message_id, photo=mock.Mock(file_name=None))


class PickCompanionTestCase(unittest.TestCase):
    def _pick(self, image, *others):
        found = pick_companion(image, list(others))
        return found and found.message_id

    def test_album_beats_neighbours(self):
        image = _post(5, group="g")
        self.assertEqual(self._pick(image, _post(4, "x"), _post(7, "y", group="g")), 7)

    def test_reply(self):
        self.assertEqual(
            self._pick(_post(5), _post(6, "x"), _post(9, "y", reply_to=5)), 9
        )
        self.assertEqual(
            self._pick(_post(5, reply_to=2), _post(2, "x"), _post(6, "y")), 2
        )

    def test_file_after_the_image_wins_ties(self):
        self.assertEqual(self._pick(_post(5), _post(4, "x"), _post(6, "y")), 6)

    def test_closest_in_time_wins(self):
        self.assertEqual(self._pick(_post(5), _post(4, "x", -1), _post(6, "y", 300)), 4)

    def test_several_images_before_one_file(self):
        for image_id in (6, 7, 8):
            self.assertEqual(self._pick(_post(image_id), _post(5), _post(9, "x")), 9)

    def test_unrelated_posts(self):
        self.assertIsNone(self._pick(_post(5), _post(6, "x", 3600)))
        self.assertIsNone(self._pick(_post(5), _post(50, "x")))
        self.assertIsNone(self._pick(_post(5, source="a"), _post(6, "x", source="b")))
        self.assertIsNone(self._pick(_post(5), _post(6)))


class NamingTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db_path = os.path.join(folder.name, "names.db")
        self.translate = mock.Mock(return_value="Celtic Ornaments")
        self.namer = self._open()

    def _open(self):
        namer = FileNamer(self.db_path, translate=self.translate)
        self.addCleanup(namer.close)
        return namer

    def test_only_foreign_names_are_sent_to_google(self):
        for name in (
            "Flexi STL Skeleton T Rex",
            "Modular_Lakeside_Village_House_UE5",
            "The Art of War",
            "Lord of the Rings - La Belle",
        ):
            self.assertFalse(needs_translation(name), name)
        for name in (
            "Кельтские орнаменты",
            "三体",
            "Papá Noel",
            "Der Herr der Ringe",
            "La casa de los espiritus",
        ):
            self.assertTrue(needs_translation(name), name)

    def test_transliteration(self):
        self.assertEqual(to_ascii("Полка для специй 🎉"), "Polka dlya spetsiy")
        self.assertEqual(to_ascii("a‮b"), "ab")
        hindi = to_ascii("हिन्दी")
        self.assertTrue(hindi.isascii() and len(hindi) >= 5, hindi)

    async def test_translation_is_remembered(self):
        self.assertEqual(
            await self.namer.english_name("Кельтские_орнаменты"), "Celtic Ornaments"
        )
        self.translate.assert_called_once_with("Кельтские орнаменты")
        await self._open().english_name("Кельтские_орнаменты")
        self.translate.assert_called_once()

    async def test_archive_volume_is_kept(self):
        for ending in (".part01", ".7z", ".7z.001"):
            self.assertEqual(
                await self.namer.english_name("Орнаменты" + ending),
                "Celtic Ornaments" + ending,
            )
        self.translate.return_value = "Long " * 100
        long_name = await self.namer.english_name("Длинное.part2")
        self.assertTrue(long_name.endswith(".part2") and len(long_name) < 130)

    async def test_failure_falls_back_and_pauses(self):
        self.translate.side_effect = OSError("offline")
        self.assertEqual(await self.namer.english_name("Полка"), "Polka")
        self.assertEqual(await self.namer.english_name("Дом"), "Dom")
        self.translate.assert_called_once()

    def test_google_answer(self):
        with mock.patch("module.file_naming.requests.get") as get:
            answer = get.return_value.json
            answer.return_value = [[["Book ", "x"], ["one", "y"]], None, "ru"]
            self.assertEqual(_google_translate("x"), "Book one")
            answer.return_value = [[["Changed", "x"]], None, "en"]
            self.assertEqual(_google_translate("Pokémon"), "Pokémon")

    async def _name(self, client, message, original, node=None):
        app = media_downloader.app
        with mock.patch.object(media_downloader, "file_namer", self.namer), mock.patch(
            "module.file_naming.asyncio.sleep", mock.AsyncMock()
        ), mock.patch.object(app, "file_name_prefix", ["message_id", "file_name"]):
            return await media_downloader._choose_file_name(
                client,
                node or TaskNode(1),
                message,
                message.document or message.photo,
                original,
            )

    async def test_file_and_image_names(self):
        book = _message(123, "Кельтские орнаменты.part1.rar")
        photo = _photo(122)
        client = mock.Mock()
        client.get_messages = mock.AsyncMock(return_value=[photo, book])
        self.assertEqual(
            await self._name(client, book, "123 - Кельтские орнаменты.part1.rar"),
            "123 - Celtic Ornaments.part1.rar",
        )
        self.assertEqual(
            await self._name(client, photo, "122 - AQAD.jpg"),
            "123 - Celtic Ornaments - img 122.jpg",
        )

    async def test_file_from_another_private_chat_is_ignored(self):
        photo = _photo(122)
        other = _message(123, "Private.pdf", chat=SimpleNamespace(id=99))
        client = mock.Mock()
        client.get_messages = mock.AsyncMock(return_value=[photo, other])
        self.assertEqual(
            await self._name(client, photo, "122 - AQAD.jpg"), "122 - AQAD.jpg"
        )

    async def test_image_matches_after_its_file_was_deleted(self):
        photo = _photo(124)
        client = mock.Mock()
        client.get_messages = mock.AsyncMock(return_value=[photo])
        await self._name(client, _message(123, "Book.epub"), "123 - Book.epub")
        self.assertEqual(
            await self._name(client, photo, "124 - AQAD.jpg"),
            "123 - Book - img 124.jpg",
        )

    async def test_name_never_changes_once_given(self):
        photo = _photo(122)
        client = mock.Mock()
        client.get_messages = mock.AsyncMock(return_value=[photo])
        self.assertEqual(
            await self._name(client, photo, "122 - AQAD.jpg"), "122 - AQAD.jpg"
        )
        client.get_messages.return_value = [photo, _message(123, "Book.epub")]
        self.namer = self._open()
        self.assertEqual(
            await self._name(client, photo, "122 - AQAD.jpg"), "122 - AQAD.jpg"
        )

    async def test_bot_and_user_message_ids_are_separate(self):
        node = TaskNode(1)
        node.client = mock.Mock()
        await self._name(mock.Mock(), _message(1, "a.zip"), "1 - a.zip")
        self.assertEqual(
            await self._name(mock.Mock(), _message(1, "b.zip"), "1 - b.zip", node),
            "1 - b.zip",
        )
