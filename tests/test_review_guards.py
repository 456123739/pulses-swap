import json
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path

from pulses import themes
from pulses.managers import PresetManager


class _Log:
    def log(self, *args, **kwargs):
        pass


class ReviewGuardTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp())
        self.db = self.base / "db"
        self.tacz = self.base / "pack" / "tacz"
        self.tacz.mkdir(parents=True)
        self.pm = PresetManager(self.db, _Log(), tacz_path=self.tacz)
        self.pm.create_preset("预设")
        self.dir = self.db / "预设"
        for name in ("a.zip", "b.zip", "c.zip"):
            with zipfile.ZipFile(self.dir / name, "w") as archive:
                archive.writestr("x.txt", name)
        self.pm.update_preset_index("预设")

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def test_downgrade_custom_state_survives_rescan(self):
        self.pm.upgrade_group("预设")
        theme_id = self.pm.theme_index("预设")["themes"][0]["id"]
        self.pm.apply_preset("预设", selection={"a.zip"}, theme_ids=[theme_id])
        self.pm.downgrade_group("预设")
        self.assertTrue(self.pm.update_preset_index("预设", from_tacz=True))
        index = json.loads((self.dir / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(set(index["gunpacks"]), {"a.zip", "b.zip", "c.zip"})
        self.assertEqual(self.pm.theme_state_of("预设")["mode"], "custom")

    def test_status_write_failure_fails_apply(self):
        original = self.pm._update_preset_status
        def broken(path, applied, strict=False):
            if strict:
                raise OSError("disk full")
            return original(path, applied)
        self.pm._update_preset_status = broken
        self.assertFalse(self.pm.apply_preset("预设", full=True))
        self.assertFalse(self.pm.presets["预设"]["applied"])

    def test_minimal_full_apply_ignores_broken_theme_index(self):
        self.pm.upgrade_group("预设")
        (self.dir / themes.FILENAME).write_text("{broken", encoding="utf-8")
        self.assertTrue(self.pm.apply_preset("预设", full=True))
        self.assertEqual({p.name for p in self.tacz.iterdir()},
                         {"a.zip", "b.zip", "c.zip"})
        self.assertTrue(self.pm.update_preset_index("预设", from_tacz=True))
        index = json.loads((self.dir / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(set(index["gunpacks"]), {"a.zip", "b.zip", "c.zip"})
        self.assertEqual(self.pm.theme_state_of("预设").get("mode"), "full")

    def test_theme_backup_not_treated_as_gunpack(self):
        self.pm.upgrade_group("预设")
        (self.dir / (themes.BACKUP_PREFIX + "x.json")).write_text("{}", encoding="utf-8")
        self.assertTrue(self.pm.apply_preset("预设", full=True))
        self.assertFalse((self.tacz / (themes.BACKUP_PREFIX + "x.json")).exists())


if __name__ == "__main__":
    unittest.main()
