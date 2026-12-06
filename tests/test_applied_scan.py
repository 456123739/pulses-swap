"""已应用预设的检查必须扫描 tacz，而不是空的 preset 目录。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from mock_lanzou import MockLanzou
from online import hashing, manifest as manifest_mod
from online.service import OnlineService, PresetRef


class AppliedScanTest(unittest.TestCase):
    def test_check_uses_tacz_root(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        preset_dir = base / "db" / "SSR"
        tacz = base / "pack" / "tacz"
        preset_dir.mkdir(parents=True)
        tacz.mkdir(parents=True)
        (tacz / "one.zip").write_bytes(b"one")
        digest = hashing.sha256_file(str(tacz / "one.zip"))
        manifest = manifest_mod.dumps({
            "schema": 2, "name": "SSR", "version": "v1", "generation": 1,
            "files": [{"path": "one.zip", "type": "zip", "size": 3,
                       "sha256": digest}]}, fmt="cfg")
        cloud = MockLanzou({"one.zip": b"one",
                            "_pulses_manifest.cfg": manifest.encode()},
                           password="")
        cloud.start()
        self.addCleanup(cloud.stop)
        service = OnlineService(base / "db", app_version="3.3.17")
        service.bind("SSR", cloud.url, "")
        plan = service.check(PresetRef("SSR", str(preset_dir), str(tacz),
                                       applied=True), role="player")
        self.assertEqual(plan.summary(), "一致 1")
        self.assertEqual([i.path for i in plan.items], ["one.zip"])


if __name__ == "__main__":
    unittest.main()
