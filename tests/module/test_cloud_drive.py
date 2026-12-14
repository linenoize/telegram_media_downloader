"""Tests for the rclone upload commands"""

import asyncio
import os
import tempfile
import unittest
from unittest import mock

from module import cloud_drive
from module.cloud_drive import CloudDrive, CloudDriveConfig

HOSTILE = 'a $(touch pwned) `id` & calc %PATH% ; "x'


class _Output:
    """Minimal stand-in for a process's stdout stream"""

    def __init__(self, lines):
        self._lines = iter(lines)

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._lines)
        except StopIteration:
            raise StopAsyncIteration from None


class RcloneTestCase(unittest.TestCase):
    def test_mkdir_does_not_use_a_shell(self):
        config = CloudDriveConfig(rclone_path="rclone")
        with mock.patch.object(cloud_drive, "Popen") as popen:
            CloudDrive.rclone_mkdir(config, f"remote:{HOSTILE}")
        self.assertEqual(
            popen.call_args.args[0], ["rclone", "mkdir", "--", f"remote:{HOSTILE}/"]
        )
        self.assertFalse(popen.call_args.kwargs.get("shell"))

    def test_upload_passes_file_name_as_one_argument(self):
        config = CloudDriveConfig(
            rclone_path="rclone",
            remote_dir="remote:dir",
            after_upload_file_delete=False,
        )
        with tempfile.TemporaryDirectory() as save_path:
            local_file = os.path.join(save_path, "chat", HOSTILE)
            proc = mock.Mock(
                stdout=_Output([b"Transferred: 1 / 1, 100%\n"]), wait=mock.AsyncMock()
            )
            with mock.patch.object(cloud_drive, "Popen"), mock.patch.object(
                asyncio, "create_subprocess_shell"
            ) as shell, mock.patch.object(
                asyncio, "create_subprocess_exec", mock.AsyncMock(return_value=proc)
            ) as execute:
                uploaded = asyncio.run(
                    CloudDrive.rclone_upload_file(config, save_path, local_file)
                )

        shell.assert_not_called()
        self.assertTrue(uploaded)
        args = execute.call_args.args
        self.assertEqual(args[:2], ("rclone", "copy"))
        self.assertEqual(args[-3:], ("--", local_file, "remote:dir//chat//"))
        self.assertEqual(config.total_upload_success_file_count, 1)


class DockerfileTestCase(unittest.TestCase):
    def test_pip_verifies_certificates(self):
        root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
        with open(os.path.join(root, "Dockerfile"), encoding="utf-8") as file:
            self.assertNotIn("--trusted-host", file.read())


if __name__ == "__main__":
    unittest.main()
