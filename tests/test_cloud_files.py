"""云端文件管理：任意文件下载到本地。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from mock_lanzou_account import MockLanzouAccount
from online.service import OnlineService


class CloudDownloadTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        self.server = MockLanzouAccount("123456", "secret")
        self.server.start()
        self.service = OnlineService(base / "db", app_version="3.3.13",
                                     account_base=self.server.base)
        self.service.login("123456", "secret")
        self.src = base / "payload.bin"
        self.src.write_bytes(b"cloud-file-content")

    def tearDown(self):
        self.server.stop()
        self.temp.cleanup()

    def test_download_cloud_file(self):
        self.service.cloud_upload("/PulsesSwap/Files", [str(self.src)])
        folder = self.service.cloud_browse("/PulsesSwap/Files")
        info = folder["files"][0]
        dest = Path(self.temp.name) / "downloaded.bin"
        result = self.service.cloud_download(
            "/PulsesSwap/Files", info["id"], info["name"], str(dest))
        self.assertTrue(result["ok"] if "ok" in result else True)
        self.assertEqual(dest.read_bytes(), b"cloud-file-content")
        self.assertEqual(result["size"], len(b"cloud-file-content"))


if __name__ == "__main__":
    unittest.main()
