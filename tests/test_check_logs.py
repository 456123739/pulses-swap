"""检查云端必须留下可排查的结构化日志。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from mock_lanzou_account import MockLanzouAccount
from online import diff
from online.service import OnlineService, PresetRef


class CheckLogTest(unittest.TestCase):
    def test_check_logs_manifest_and_compare_fields(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        root = base / "dev" / "日志预设"
        root.mkdir(parents=True)
        (root / "alpha.zip").write_bytes(b"alpha")
        logs = []
        server = MockLanzouAccount("123456", "secret")
        server.start()
        self.addCleanup(server.stop)
        service = OnlineService(
            base / "db", app_version="3.3.16", account_base=server.base,
            log=lambda message, level="INFO", **_: logs.append(str(message)))
        service.login("123456", "secret")
        service.set_cloud_path("日志预设", "/PulsesSwap/日志预设")
        ref = PresetRef("日志预设", str(root), str(root))
        plan = service.publish_plan(ref)
        self.assertTrue(service.publish(
            ref, plan, diff.selection_of(plan), version="v1").ok)
        logs.clear()
        service.check(ref, role="developer")
        text = "\n".join(logs)
        for event in ("check.start", "cloud.manifest.selected",
                      "local.manifest.write", "compare.done"):
            self.assertIn(event, text)
        self.assertIn("files=", text)
        self.assertIn("entries=", text)
        self.assertIn("counts=", text)


if __name__ == "__main__":
    unittest.main()
