import json
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path

from pulses import themes
from pulses.managers import PresetManager


class _Log:
    def __init__(self):
        self.lines = []

    def log(self, message, level="INFO", verbose=True):
        self.lines.append((level, message))


class PresetGroupManagerTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp())
        self.db = self.base / "db"
        self.tacz = self.base / "pack" / "tacz"
        self.tacz.mkdir(parents=True)
        self.log = _Log()
        self.pm = PresetManager(self.db, self.log, tacz_path=self.tacz)
        self.assertTrue(self.pm.create_preset("大预设"))
        self.preset_dir = self.db / "大预设"
        for name in ("a.zip", "b.zip", "c.zip"):
            with zipfile.ZipFile(self.preset_dir / name, "w") as archive:
                archive.writestr(f"{name}.txt", name)
        self.assertTrue(self.pm.update_preset_index("大预设"))

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def test_upgrade_creates_default_theme_without_moving_files(self):
        before = {p.name for p in self.preset_dir.iterdir()
                  if not themes.is_metadata_name(p.name)}
        details = self.pm.upgrade_group("大预设")
        self.assertTrue(details["group"])
        self.assertEqual(details["stats"]["total"], 3)
        self.assertEqual(len(details["themes"]), 1)
        self.assertEqual(details["themes"][0]["name"], "全部枪包")
        self.assertEqual({p.name for p in self.preset_dir.iterdir()
                          if not themes.is_metadata_name(p.name)}, before)
        self.assertFalse(any(self.tacz.iterdir()))

    def test_overlap_saved_and_union_applied(self):
        self.pm.upgrade_group("大预设")
        data = self.pm.theme_index("大预设")
        default_id = data["themes"][0]["id"]
        details = self.pm.save_themes("大预设", [
            {"id": default_id, "name": "现代", "description": "",
             "gunpacks": ["a.zip", "b.zip"]},
            {"name": "共享", "description": "",
             "gunpacks": ["b.zip", "c.zip"]},
        ])
        self.assertEqual(details["stats"]["shared"], 1)
        self.assertEqual(len(details["themes"]), 2)
        self.assertEqual(details["stats"]["assigned"], 3)
        first = details["themes"][0]["id"]
        self.assertTrue(self.pm.apply_preset(
            "大预设", selection={"a.zip", "b.zip"}, theme_ids=[first]))
        self.assertEqual({p.name for p in self.tacz.iterdir()},
                         {"a.zip", "b.zip"})
        self.assertEqual({p.name for p in self.preset_dir.iterdir()},
                         {"c.zip", "index.json", "version.txt",
                          "_pulses_themes.json"})
        # 父索引必须仍是三个
        self.assertEqual(len(self.pm.presets["大预设"]["gunpacks"]), 3)
        # 从 tacz 回读也不能缩水
        self.assertTrue(self.pm.update_preset_index("大预设", from_tacz=True))
        self.assertEqual(len(self.pm.presets["大预设"]["gunpacks"]), 3)

    def test_reapply_same_group_different_theme(self):
        self.pm.upgrade_group("大预设")
        data = self.pm.theme_index("大预设")
        default_id = data["themes"][0]["id"]
        details = self.pm.save_themes("大预设", [
            {"id": default_id, "name": "A", "gunpacks": ["a.zip"]},
            {"name": "B", "gunpacks": ["b.zip", "c.zip"]},
        ])
        a_id, b_id = [item["id"] for item in details["themes"]]
        self.assertTrue(self.pm.apply_preset(
            "大预设", selection={"a.zip"}, theme_ids=[a_id]))
        self.assertEqual({p.name for p in self.tacz.iterdir()}, {"a.zip"})
        self.assertTrue(self.pm.apply_preset(
            "大预设", selection={"b.zip", "c.zip"}, theme_ids=[b_id]))
        self.assertEqual({p.name for p in self.tacz.iterdir()},
                         {"b.zip", "c.zip"})
        self.assertEqual(len(self.pm.presets["大预设"]["gunpacks"]), 3)
        self.assertEqual(self.pm.theme_state_of("大预设")["themes"], [b_id])

    def test_full_reload_of_already_applied_group_is_not_a_noop(self):
        self.pm.upgrade_group("大预设")
        data = self.pm.theme_index("大预设")
        theme_id = data["themes"][0]["id"]
        self.assertTrue(self.pm.apply_preset(
            "大预设", selection={"a.zip"}, theme_ids=[theme_id]))
        self.assertEqual({p.name for p in self.tacz.iterdir()}, {"a.zip"})
        self.assertTrue(self.pm.apply_preset("大预设", full=True))
        self.assertEqual({p.name for p in self.tacz.iterdir()},
                         {"a.zip", "b.zip", "c.zip"})
        self.assertEqual(self.pm.theme_state_of("大预设")["mode"], "full")

    def test_downgrade_keeps_full_parent_index_after_partial_load(self):
        self.pm.upgrade_group("大预设")
        data = self.pm.theme_index("大预设")
        theme_id = data["themes"][0]["id"]
        self.pm.apply_preset("大预设", selection={"a.zip"}, theme_ids=[theme_id])
        self.pm.downgrade_group("大预设")
        index = json.loads((self.preset_dir / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(set(index["gunpacks"]), {"a.zip", "b.zip", "c.zip"})
        self.assertEqual({p.name for p in self.tacz.iterdir()}, {"a.zip"})

    def test_rename_moves_theme_state_key(self):
        self.pm.upgrade_group("大预设")
        data = self.pm.theme_index("大预设")
        theme_id = data["themes"][0]["id"]
        self.pm.apply_preset("大预设", selection={"a.zip"}, theme_ids=[theme_id])
        self.assertTrue(self.pm.rename_preset("大预设", "新预设"))
        self.assertEqual(self.pm.theme_state_of("新预设")["themes"], [theme_id])
        self.assertNotIn("大预设", self.pm.theme_state.get("presets", {}))

    def test_state_persists_across_manager_reload(self):
        self.pm.upgrade_group("大预设")
        data = self.pm.theme_index("大预设")
        theme_id = data["themes"][0]["id"]
        self.assertTrue(self.pm.apply_preset(
            "大预设", selection={"a.zip"}, theme_ids=[theme_id]))
        reloaded = PresetManager(self.db, self.log, tacz_path=self.tacz)
        reloaded.load_all_presets()
        state = reloaded.theme_state_of("大预设")
        self.assertEqual(state["mode"], "themes")
        self.assertEqual(state["themes"], [theme_id])

    def test_downgrade_keeps_tacz_untouched(self):
        self.pm.upgrade_group("大预设")
        data = self.pm.theme_index("大预设")
        theme_id = data["themes"][0]["id"]
        self.pm.apply_preset("大预设", selection={"a.zip", "b.zip"},
                             theme_ids=[theme_id])
        before = {p.name for p in self.tacz.iterdir()}
        self.pm.downgrade_group("大预设")
        self.assertFalse(self.pm.is_group("大预设"))
        self.assertEqual({p.name for p in self.tacz.iterdir()}, before)
        self.assertTrue(self.pm.presets["大预设"]["applied"])
        self.assertTrue((self.preset_dir / themes.FILENAME).exists() is False)
        backups = list(self.preset_dir.glob(themes.BACKUP_PREFIX + "*"))
        self.assertEqual(len(backups), 1)

    def test_rename_keeps_theme_index_valid(self):
        self.pm.upgrade_group("大预设")
        self.assertTrue(self.pm.rename_preset("大预设", "新预设"))
        data = self.pm.theme_index("新预设")
        self.assertEqual(data["preset"], "新预设")
        self.assertEqual(len(data["themes"]), 1)

    def test_invalid_reference_rejected(self):
        self.pm.upgrade_group("大预设")
        with self.assertRaises(themes.ThemeError):
            self.pm.save_themes("大预设", [
                {"name": "坏主题", "gunpacks": ["missing.zip"]},
            ])

    def test_delete_applied_theme_rejected(self):
        self.pm.upgrade_group("大预设")
        data = self.pm.theme_index("大预设")
        theme_id = data["themes"][0]["id"]
        self.pm.apply_preset("大预设", selection={"a.zip"}, theme_ids=[theme_id])
        with self.assertRaises(themes.ThemeError):
            self.pm.save_themes("大预设", [])

    def test_last_theme_cannot_be_removed(self):
        self.pm.upgrade_group("大预设")
        with self.assertRaises(themes.ThemeError):
            self.pm.save_themes("大预设", [])




class PresetGroupAuditRegressionTests(PresetGroupManagerTests):
    def test_full_load_does_not_move_theme_backups_to_tacz(self):
        self.pm.upgrade_group("大预设")
        backup = self.preset_dir / "_pulses_themes.backup-test.json"
        backup.write_text("backup", encoding="utf-8")
        self.assertTrue(self.pm.apply_preset("大预设", full=True))
        self.assertEqual({p.name for p in self.tacz.iterdir()},
                         {"a.zip", "b.zip", "c.zip"})
        self.assertTrue(backup.is_file())

    def test_stale_editor_revision_is_rejected(self):
        self.pm.upgrade_group("大预设")
        revision = self.pm.theme_index("大预设")["revision"]
        self.pm.save_themes("大预设", [
            {"name": "其他编辑", "gunpacks": ["a.zip"]},
        ], expected_revision=revision)
        with self.assertRaises(themes.ThemeError):
            self.pm.save_themes("大预设", [
                {"name": "旧窗口", "gunpacks": ["b.zip"]},
            ], expected_revision=revision)

    def test_downgraded_partial_preset_reports_custom_not_full(self):
        self.pm.upgrade_group("大预设")
        theme_id = self.pm.theme_index("大预设")["themes"][0]["id"]
        self.pm.apply_preset("大预设", selection={"a.zip"}, theme_ids=[theme_id])
        self.pm.downgrade_group("大预设")
        state = self.pm.theme_state_of("大预设")
        self.assertEqual(state["mode"], "custom")


if __name__ == "__main__":
    unittest.main()
