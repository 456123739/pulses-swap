import json
import tempfile
import unittest
from pathlib import Path

from pulses import themes


class ThemeIndexTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.all = {"a.zip": {}, "b.zip": {}, "c.zip": {}}

    def _data(self):
        data = themes.empty("测试预设")
        data["themes"] = [
            themes.create_theme("现代", ["a.zip", "b.zip"]),
            themes.create_theme("共享", ["b.zip", "c.zip"]),
        ]
        data["revision"] = 1
        data["index_sha256"] = themes.checksum(data)
        return data

    def test_empty_index_is_valid(self):
        data = themes.empty("预设")
        self.assertEqual(data["themes"], [])
        self.assertEqual(data["schema"], 1)
        self.assertTrue(data["index_sha256"])

    def test_roundtrip_and_checksum(self):
        path = self.dir / themes.FILENAME
        saved = themes.save(path, self._data(), preset="测试预设",
                            gunpacks=self.all)
        loaded = themes.load(path, preset="测试预设", gunpacks=self.all)
        self.assertEqual(loaded["revision"], saved["revision"])
        self.assertEqual(len(loaded["themes"]), 2)
        self.assertEqual(loaded["index_sha256"], saved["index_sha256"])

    def test_tamper_is_rejected(self):
        path = self.dir / themes.FILENAME
        themes.save(path, self._data(), preset="测试预设", gunpacks=self.all)
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw["themes"][0]["gunpacks"] = ["c.zip"]
        path.write_text(json.dumps(raw), encoding="utf-8")
        with self.assertRaises(themes.ThemeError):
            themes.load(path, preset="测试预设", gunpacks=self.all)

    def test_duplicate_name_rejected_case_insensitive(self):
        data = self._data()
        data["themes"][1]["name"] = "现代"
        data["index_sha256"] = themes.checksum(data)
        with self.assertRaises(themes.ThemeError):
            themes.normalize(data, preset="测试预设", gunpacks=self.all)

    def test_missing_gunpack_reports_name(self):
        data = self._data()
        data["themes"][0]["gunpacks"].append("missing.zip")
        data["index_sha256"] = themes.checksum(data)
        with self.assertRaises(themes.ThemeError) as ctx:
            themes.normalize(data, preset="测试预设", gunpacks=self.all)
        self.assertIn("missing.zip", str(ctx.exception))

    def test_empty_theme_rejected(self):
        data = self._data()
        data["themes"][0]["gunpacks"] = []
        data["index_sha256"] = themes.checksum(data)
        with self.assertRaises(themes.ThemeError):
            themes.normalize(data, preset="测试预设", gunpacks=self.all)

    def test_overlap_allowed_and_union_dedupes(self):
        data = themes.normalize(self._data(), preset="测试预设",
                                gunpacks=self.all)
        self.assertEqual(themes.union_gunpacks(data, None),
                         ["a.zip", "b.zip", "c.zip"])
        self.assertEqual(themes.stats(data, self.all)["shared"], 1)

    def test_selection_order_and_unknown(self):
        data = themes.normalize(self._data(), preset="测试预设",
                                gunpacks=self.all)
        ids = [theme["id"] for theme in data["themes"]]
        self.assertEqual(themes.union_gunpacks(data, [ids[1]]), ["b.zip", "c.zip"])
        with self.assertRaises(themes.ThemeError):
            themes.union_gunpacks(data, ["th_deadbeef"])

    def test_cloud_name_changes_with_revision_and_ref(self):
        data = themes.normalize(self._data(), preset="测试预设",
                                gunpacks=self.all)
        first = themes.cloud_name(data)
        self.assertRegex(first, r"^_pulses_themes\.[0-9a-f]{8}\.cfg$")
        ref = themes.manifest_ref(data, first)
        self.assertEqual(ref["path"], first)
        self.assertEqual(ref["themes"], 2)
        self.assertGreater(ref["size"], 0)

    def test_backup(self):
        path = self.dir / themes.FILENAME
        themes.save(path, self._data(), preset="测试预设", gunpacks=self.all)
        backup = themes.backup(path)
        self.assertIsNotNone(backup)
        self.assertTrue(backup.is_file())
        self.assertIn(themes.BACKUP_PREFIX, backup.name)

    def test_duplicate_gunpack_inside_theme_dedupes(self):
        data = self._data()
        data["themes"][0]["gunpacks"] = ["a.zip", "a.zip", "b.zip"]
        path = self.dir / themes.FILENAME
        themes.save(path, data, preset="测试预设", gunpacks=self.all)
        clean = themes.load(path, preset="测试预设", gunpacks=self.all)
        self.assertEqual(clean["themes"][0]["gunpacks"], ["a.zip", "b.zip"])


if __name__ == "__main__":
    unittest.main()
