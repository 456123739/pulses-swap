"""预设缓存里的旧版本绝对路径要迁移到当前数据库。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pulses.managers import PresetManager


class _Log:
    def __init__(self):
        self.lines = []

    def log(self, message, level="INFO", **_kwargs):
        self.lines.append((level, message))


class PresetPathTest(unittest.TestCase):
    def test_cached_old_path_is_rebased(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        db = base / "NRG-1.16.0" / "PulsesSwap_database"
        current = db / "SSR"
        current.mkdir(parents=True)
        old = base / "NRG-1.15.3" / "PulsesSwap_database" / "SSR"
        old.mkdir(parents=True)
        log = _Log()
        manager = PresetManager(db, log)
        manager.presets = {"SSR": {"path": str(old), "name": "SSR",
                                   "version": "v1", "gunpacks": {},
                                   "applied": False}}
        manager._rebase_cached_paths()
        self.assertEqual(Path(manager.presets["SSR"]["path"]).resolve(),
                         current.resolve())
        self.assertTrue(any("预设路径已迁移" in text for _, text in log.lines))


if __name__ == "__main__":
    unittest.main()
