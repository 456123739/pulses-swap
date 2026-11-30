"""上传取消：流式请求体必须在下一个块就停下，不能等整文件传完。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from online.errors import CancelledError
from online.provider_lanzou_account import _UploadBody


class UploadCancelTest(unittest.TestCase):
    def test_cancel_stops_body(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "big.bin")
            Path(path).write_bytes(b"x" * 1024 * 1024)
            calls = {"n": 0}

            def cancel():
                calls["n"] += 1
                return calls["n"] > 2

            body = _UploadBody(b"--p\r\n", path, b"\r\n--p--\r\n",
                               cancel=cancel)
            with self.assertRaises(CancelledError):
                while body.read(1024):
                    pass
            body.close()

    def test_cancel_checked_before_each_block(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "one.bin")
            Path(path).write_bytes(b"x" * 64)
            body = _UploadBody(b"", path, b"", cancel=lambda: True)
            with self.assertRaises(CancelledError):
                body.read(8192)
            body.close()


if __name__ == "__main__":
    unittest.main()
