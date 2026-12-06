"""账号目录的 share 链接应校准到当前 cloud_path。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from online.service import OnlineService


class _Account:
    def find_path(self, path):
        return 7 if path == "/PulsesSwap/SSR" else None

    def folder_share(self, folder):
        assert folder == 7
        return {"url": "https://example.lanzoul.com/bnew", "password": "pwd"}


class ShareRefreshTest(unittest.TestCase):
    def test_refreshes_bound_url_from_account(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        service = OnlineService(Path(temp.name) / "db", app_version="3.3.19")
        service.sources.put("SSR", {
            "cloud_path": "/PulsesSwap/SSR",
            "lanzou": {"url": "https://example.lanzoul.com/bold",
                       "password": "old"},
        })
        service._account = _Account()
        service._refresh_account_share("SSR")
        record = service.sources.get("SSR")
        self.assertEqual(record["lanzou"]["url"],
                         "https://example.lanzoul.com/bnew")
        self.assertEqual(record["lanzou"]["password"], "pwd")
        self.assertEqual(record["folder_id"], 7)


if __name__ == "__main__":
    unittest.main()
