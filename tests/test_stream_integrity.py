"""下载完整性：短包、gzip 截断都必须是可重试的网络错误，而不是崩溃或落盘。"""
from __future__ import annotations

import gzip
import http.server
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from online.errors import NetworkError
from online.provider_lanzou import LanzouShare

GOOD = b"x" * 100
GZIP = gzip.compress(b"y" * 200)


class _Server(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send(self, status, body, headers=None):
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def do_GET(self):
        if self.path == "/good.bin":
            return self._send(200, GOOD, {"Content-Type": "application/octet-stream"})
        if self.path == "/short.bin":
            # 声称 100，只给 99：必须失败
            body = b"x" * 99
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", "100")
            self.send_header("Connection", "close")
            self.close_connection = True
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
            return
        if self.path == "/gzip-truncated.bin":
            body = GZIP[: max(1, len(GZIP) // 2)]
            return self._send(200, body, {
                "Content-Type": "application/octet-stream",
                "Content-Encoding": "gzip",
            })
        return self._send(404, b"")


class StreamIntegrityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Server)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.target = os.path.join(self.temp.name, "out.bin")
        self.share = LanzouShare("https://example.lanzoul.com/b123", retries=1,
                                 timeout=5, sleep=lambda _s: None)

    def tearDown(self):
        self.temp.cleanup()

    def test_exact_body_succeeds(self):
        size = self.share._stream(f"{self.base}/good.bin", self.target)
        self.assertEqual(size, len(GOOD))
        self.assertEqual(Path(self.target).read_bytes(), GOOD)

    def test_short_body_is_rejected(self):
        with self.assertRaises(NetworkError):
            self.share._stream(f"{self.base}/short.bin", self.target,
                               expected_size=100)
        self.assertFalse(os.path.exists(self.target))

    def test_gzip_truncated_is_network_error(self):
        with self.assertRaises(NetworkError) as ctx:
            self.share._stream(f"{self.base}/gzip-truncated.bin", self.target)
        self.assertTrue(getattr(ctx.exception, "retryable", False))
        self.assertFalse(os.path.exists(self.target))


if __name__ == "__main__":
    unittest.main()
