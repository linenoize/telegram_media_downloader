"""test app"""

import os
import sys
import tempfile
import unittest
from unittest import mock

from ruamel.yaml import YAML

import module.app
from module.app import Application, ChatDownloadConfig, DownloadStatus

sys.path.append("..")  # Adds higher directory to python modules path.


class AppTestCase(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        config_test = os.path.join(os.path.abspath("."), "config_test.yaml")
        data_test = os.path.join(os.path.abspath("."), "data_test.yaml")
        if os.path.exists(config_test):
            os.remove(config_test)
        if os.path.exists(data_test):
            os.remove(data_test)

    def test_docker_save_path_is_not_written_to_config(self):
        app = Application("", "")
        config = {
            "api_id": 1,
            "api_hash": "x",
            "media_types": [],
            "file_formats": {},
            "save_path": "D:\\Downloads",
        }
        app.config = config
        with mock.patch.dict(os.environ, {"TMD_SAVE_PATH": "/app/downloads"}):
            app.assign_config(config)
            app.update_config(False)
        self.assertEqual(app.save_path, "/app/downloads")
        self.assertEqual(app.config["save_path"], "D:\\Downloads")

        with mock.patch.dict(os.environ, {"TMD_SAVE_PATH": ""}):
            app.assign_config(config)
        self.assertEqual(app.save_path, "D:\\Downloads")

    def test_app(self):
        app = Application("", "")
        self.assertEqual(app.save_path, os.path.join(os.path.abspath("."), "downloads"))
        self.assertEqual(app.proxy, {})
        self.assertEqual(app.restart_program, False)

        app.chat_download_config[123] = ChatDownloadConfig()
        app.chat_download_config[123].last_read_message_id = 13
        app.chat_download_config[123].node.download_status[
            6
        ] = DownloadStatus.Downloading
        app.chat_download_config[123].ids_to_retry.append(7)
        # download success
        app.chat_download_config[123].node.download_status[
            8
        ] = DownloadStatus.SuccessDownload
        app.chat_download_config[123].finish_task += 1
        # download success
        app.chat_download_config[123].node.download_status[
            10
        ] = DownloadStatus.SuccessDownload
        app.chat_download_config[123].finish_task += 1
        # not exist message
        app.chat_download_config[123].node.download_status[
            13
        ] = DownloadStatus.SuccessDownload
        app.config["chat"] = [{"chat_id": 123, "last_read_message_id": 5}]

        app.update_config(False)

        self.assertEqual(
            app.chat_download_config[123].last_read_message_id + 1,
            app.config["chat"][0]["last_read_message_id"],
        )
        self.assertEqual(
            [6, 7],
            app.app_data["chat"][0]["ids_to_retry"],
        )

    def _app_in(self, folder):
        app = Application(
            os.path.join(folder, "config.yaml"), os.path.join(folder, "data.yaml")
        )
        app.session_file_path = folder
        return app

    def test_update_config_matches_chats_by_id(self):
        with tempfile.TemporaryDirectory() as folder:
            app = self._app_in(folder)
            # Chat 1 was removed from config.yaml but is still in data.yaml
            app.config["chat"] = [{"chat_id": 2}]
            app.app_data["chat"] = [
                {"chat_id": 1, "ids_to_retry": [11]},
                {"chat_id": 2, "ids_to_retry": [22]},
            ]
            app.chat_download_config[2] = ChatDownloadConfig()
            app.chat_download_config[2].ids_to_retry = [22, 23]
            app.chat_download_config[2].finish_task = 1
            app.chat_download_config[2].last_read_message_id = 50
            app.update_config()

            with open(app.app_data_file, encoding="utf-8") as file:
                data = YAML(typ="safe").load(file)
            with open(app.config_file, encoding="utf-8") as file:
                config = YAML(typ="safe").load(file)
        self.assertEqual(
            {it["chat_id"]: sorted(it["ids_to_retry"]) for it in data["chat"]},
            {1: [11], 2: [22, 23]},
        )
        self.assertEqual(config["chat"], [{"chat_id": 2, "last_read_message_id": 51}])

    def test_failed_save_keeps_the_old_config(self):
        with tempfile.TemporaryDirectory() as folder:
            app = self._app_in(folder)
            with open(app.config_file, "w", encoding="utf-8") as file:
                file.write("api_id: 1\n")
            with mock.patch("module.app._yaml") as mock_yaml:
                mock_yaml.dump.side_effect = RuntimeError("cannot represent")
                with self.assertRaises(RuntimeError):
                    app.update_config()
            with open(app.config_file, encoding="utf-8") as file:
                self.assertEqual(file.read(), "api_id: 1\n")

    def test_save_when_the_file_cannot_be_replaced(self):
        """Docker mounts config.yaml as a single file"""
        with tempfile.TemporaryDirectory() as folder:
            app = self._app_in(folder)
            with mock.patch("module.app.os.replace", side_effect=OSError("busy")):
                app.update_config()
            with open(app.config_file, encoding="utf-8") as file:
                self.assertIn("language: EN", file.read())
            self.assertTrue(os.path.exists(f"{app.config_file}.bak"))
            self.assertFalse(os.path.exists(f"{app.config_file}.tmp"))

    def test_empty_config_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            app = self._app_in(folder)
            with open(app.config_file, "w", encoding="utf-8"):
                pass
            with self.assertRaises(ValueError):
                app.load_config()
