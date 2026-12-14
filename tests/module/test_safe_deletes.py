"""Messages and files may only be deleted once their content is safe elsewhere"""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import media_downloader
from module import bot as bot_module
from module.app import Application, DownloadStatus, ForwardStatus, TaskNode, TaskType
from module.cleanup import CleanupManager
from module.pyrogram_extension import proc_cache_forward, upload_telegram_chat


def _client():
    client = mock.Mock()
    client.delete_messages = mock.AsyncMock()
    return client


def _deleted_ids(client):
    return sorted(
        it
        for call in client.delete_messages.call_args_list
        for it in call.kwargs["message_ids"]
    )


class CleanupOwnerTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_each_message_is_deleted_by_the_client_it_came_from(self):
        user, bot = _client(), _client()
        manager = CleanupManager(
            SimpleNamespace(log_file_path=".", chat_download_config={}), user
        )
        manager.add_bot_status_message(bot, 5, 100)
        manager.add_skipped_message(bot, 5, 101)
        manager.add_skipped_message(user, 5, 200)
        with mock.patch("module.cleanup.asyncio.sleep", mock.AsyncMock()):
            await manager.perform_cleanup()
        self.assertEqual(_deleted_ids(bot), [100, 101])
        self.assertEqual(_deleted_ids(user), [200])


class DownloadTaskTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        media_downloader._undeletable_chats.clear()
        self.app = media_downloader.app
        patcher = mock.patch.object(self.app, "delete_after_download", True)
        patcher.start()
        self.addCleanup(patcher.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = os.path.join(folder.name, "book.epub")
        with open(self.file, "w", encoding="utf-8") as file:
            file.write("book")

    async def _run(self, node, status, forward=None):
        client = _client()
        message = mock.Mock(id=7, media_group_id=None)
        file_name = self.file if status is DownloadStatus.SuccessDownload else None
        with mock.patch.object(
            media_downloader,
            "download_media",
            mock.AsyncMock(return_value=(status, file_name)),
        ), mock.patch(
            "module.pyrogram_extension.upload_telegram_chat_message",
            mock.AsyncMock(return_value=forward),
        ), mock.patch.object(
            media_downloader, "report_bot_download_status", mock.AsyncMock()
        ):
            await media_downloader.download_task(client, message, node)
        return client

    async def test_deleted_after_download_by_default(self):
        self.assertTrue(Application("", "").delete_after_download)
        client = await self._run(TaskNode(1), DownloadStatus.SuccessDownload)
        client.delete_messages.assert_awaited_once_with(chat_id=1, message_ids=[7])

    async def test_kept_when_switched_off_or_not_downloaded(self):
        for status in (DownloadStatus.FailedDownload, DownloadStatus.SkipDownload):
            client = await self._run(TaskNode(1), status)
            client.delete_messages.assert_not_called()
        self.app.delete_after_download = False
        client = await self._run(TaskNode(1), DownloadStatus.SuccessDownload)
        client.delete_messages.assert_not_called()

    async def test_failed_forward_keeps_message_and_file(self):
        client = await self._run(
            TaskNode(1, upload_telegram_chat_id=2),
            DownloadStatus.SuccessDownload,
            ForwardStatus.FailedForward,
        )
        client.delete_messages.assert_not_called()
        self.assertTrue(os.path.exists(self.file))

    async def test_successful_forward_removes_both(self):
        client = await self._run(
            TaskNode(1, upload_telegram_chat_id=2),
            DownloadStatus.SuccessDownload,
            ForwardStatus.SuccessForward,
        )
        client.delete_messages.assert_awaited_once()
        self.assertFalse(os.path.exists(self.file))

    async def test_no_permission_is_tried_once_per_chat(self):
        client = _client()
        client.delete_messages.side_effect = (
            media_downloader.pyrogram.errors.MessageDeleteForbidden()
        )
        for message_id in (1, 2):
            await media_downloader.delete_downloaded_messages(
                client, TaskNode(1), [message_id]
            )
        self.assertEqual(client.delete_messages.await_count, 1)


async def _forward(client, _user, app, node, message, _file):
    return await proc_cache_forward(client, node, message, True, app)


class AlbumForwardTestCase(unittest.IsolatedAsyncioTestCase):
    async def _forward_album(self, sent):
        """Forward a two-item album: ids reported safe after each item, files left"""
        app = Application("", "")
        node = TaskNode(1, upload_telegram_chat_id=2)
        node.media_group_ids["g"] = {1: mock.Mock(), 2: mock.Mock()}
        results = []
        with tempfile.TemporaryDirectory() as folder, mock.patch(
            "module.pyrogram_extension.upload_telegram_chat_message", _forward
        ), mock.patch(
            "module.pyrogram_extension.send_media_group_v2",
            mock.AsyncMock(return_value=sent),
        ):
            for i in (1, 2):
                file_name = os.path.join(folder, str(i))
                with open(file_name, "w", encoding="utf-8") as file:
                    file.write("x")
                node.download_status[i] = DownloadStatus.SuccessDownload
                node.upload_status[i] = mock.sentinel.done
                results.append(
                    await upload_telegram_chat(
                        mock.Mock(),
                        mock.Mock(),
                        app,
                        node,
                        mock.Mock(id=i, media_group_id="g"),
                        DownloadStatus.SuccessDownload,
                        file_name,
                    )
                )
            return results, sorted(os.listdir(folder))

    async def test_album_is_cleaned_up_only_after_it_was_sent(self):
        self.assertEqual(await self._forward_album(sent=True), ([[], [1, 2]], []))

    async def test_unsent_album_is_kept(self):
        self.assertEqual(await self._forward_album(sent=False), ([[], []], ["1", "2"]))


def _write(path, text):
    with open(path, "w", encoding="utf-8") as file:
        file.write(text)


class SavedFileTestCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.path = os.path.join(self.folder, "1 - a.rar")

    def test_partial_file_is_not_a_finished_download(self):
        find = media_downloader._find_free_path
        self.assertEqual(find(self.path, 10), (self.path, False))
        _write(self.path, "12345")
        self.assertEqual(find(self.path, 10), (self.path, False))
        self.assertEqual(find(self.path, 5), (self.path, True))

    def test_different_file_is_not_overwritten_without_message_ids(self):
        _write(self.path, "12345")
        find = media_downloader._find_free_path
        with mock.patch.object(media_downloader.app, "file_name_prefix", ["file_name"]):
            path, saved = find(self.path, 10)
            self.assertEqual(os.path.basename(path), "1 - a (2).rar")
            self.assertFalse(saved)
            _write(path, "1234567890")
            self.assertEqual(find(self.path, 10), (path, True))

    def test_move_to_another_drive(self):
        temp = os.path.join(self.folder, "temp")
        _write(temp, "new")
        real_replace = os.replace

        def replace(source, target):
            if source == temp:
                raise OSError("different drive")
            real_replace(source, target)

        with mock.patch.object(media_downloader.os, "replace", replace):
            media_downloader._move_to_download_path(temp, self.path)
        self.assertEqual(os.listdir(self.folder), ["1 - a.rar"])

    def test_interrupted_move_leaves_no_file_behind(self):
        temp = os.path.join(self.folder, "temp")
        _write(temp, "new")

        def copy(_, target):
            _write(target, "n")
            raise OSError("disk full")

        with mock.patch.object(
            media_downloader.os, "replace", side_effect=OSError("different drive")
        ), mock.patch.object(media_downloader.shutil, "copyfile", copy):
            with self.assertRaises(OSError):
                media_downloader._move_to_download_path(temp, self.path)
        self.assertEqual(os.listdir(self.folder), ["temp"])

    def test_only_old_partial_files_are_removed_from_temp(self):
        for name in ("old.rar.temp", "new.rar.temp", "old.rar"):
            _write(os.path.join(self.folder, name), "x")
        for name in ("old.rar.temp", "old.rar"):
            os.utime(os.path.join(self.folder, name), (1, 1))
        with mock.patch.object(media_downloader.app, "temp_save_path", self.folder):
            media_downloader._remove_stale_temp_files()
        self.assertEqual(sorted(os.listdir(self.folder)), ["new.rar.temp", "old.rar"])


class StopTestCase(unittest.IsolatedAsyncioTestCase):
    def test_stop_all_only_stops_that_type(self):
        bot = bot_module.DownloadBot()
        download = TaskNode(1, task_id=1)
        listen = TaskNode(2, task_id=2, task_type=TaskType.ListenForward)
        bot.add_task_node(download)
        bot.add_task_node(listen)
        bot.stop_task("all", TaskType.ListenForward)
        self.assertTrue(listen.is_stop_transmission)
        self.assertFalse(download.is_stop_transmission)

    async def test_stop_listen_forward_stops_forwarding(self):
        bot = bot_module.DownloadBot()
        node = TaskNode(1, task_id=1, task_type=TaskType.ListenForward)
        node.is_running = True
        bot.listen_forward_chat[1] = node
        checked = []
        rounds = []

        async def check(_client, chat_id, _node, _last):
            checked.append(chat_id)
            return 10

        async def sleep(_):
            rounds.append(1)
            node.stop_transmission()
            bot.is_running = len(rounds) < 3

        with mock.patch.object(bot_module, "_bot", bot), mock.patch.object(
            bot_module, "check_new_messages", check
        ), mock.patch.object(bot_module.asyncio, "sleep", sleep):
            await bot_module.start_message_monitor()
        self.assertEqual(checked, [1])
        self.assertEqual(bot.listen_forward_chat, {})

    def test_bot_settings_are_saved_where_they_are_loaded(self):
        with tempfile.TemporaryDirectory() as folder:
            bot = bot_module.DownloadBot()
            bot.config_path = os.path.join(folder, "bot.yaml")
            bot.download_filter = ["id > 5"]
            bot.update_config()
            with open(bot.config_path, encoding="utf-8") as file:
                self.assertIn("id > 5", file.read())
