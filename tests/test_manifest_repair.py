"""云端 manifest 修复：名称一一对应才允许只上传清单。"""
from __future__ import annotations

import tempfile
import unittest
import zipfile
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from mock_lanzou_account import MockLanzouAccount
from online import diff, manifest as manifest_mod
from online.errors import SourceError
from online.provider_lanzou import MANIFEST_NAME, is_manifest_name, is_manifest_name
from online.repair import build_plan, normalize_cloud_name
from online.service import OnlineService, PresetRef


def write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def make_zip(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("tacz/gun.json", payload)


class RepairPlanTest(unittest.TestCase):
    def setUp(self):
        self.entries = [
            {"path": "alpha.zip", "type": "zip", "size": 5,
             "sha256": "a" * 64, "packed_size": 5, "packed_sha256": "a" * 64},
            {"path": "beta.zip", "type": "folder", "target": "beta",
             "size": 9, "files": 2, "sha256": "b" * 64, "packed_size": 0},
        ]
        self.cloud = [
            {"name": "alpha.aaaaaaaa.zip", "id": 1, "size": "5 B"},
            {"name": "beta.bbbbbbbb.zip", "id": 2, "size": "7 B"},
            {"name": MANIFEST_NAME, "id": 3, "size": "1 K"},
        ]

    def test_fingerprint_names_match(self):
        plan = build_plan(self.entries, self.cloud, preset="p",
                          version="v1", generation=3)
        self.assertTrue(plan["ok"], plan)
        self.assertEqual(plan["matched_count"], 2)
        files = {f["path"]: f for f in plan["manifest"]["files"]}
        self.assertEqual(files["alpha.zip"]["cloud"], "alpha.aaaaaaaa.zip")
        self.assertEqual(files["beta.zip"]["cloud"], "beta.bbbbbbbb.zip")
        self.assertEqual(files["beta.zip"]["packed_size"], 7)
        self.assertNotIn("packed_sha256", files["beta.zip"])

    def test_extra_cloud_file_is_refused(self):
        cloud = self.cloud + [{"name": "rogue.zip", "id": 9, "size": "1 B"}]
        plan = build_plan(self.entries, cloud, preset="p",
                          version="v1", generation=1)
        self.assertFalse(plan["ok"])
        self.assertEqual(plan["extra"], ["rogue.zip"])
        self.assertIn("多出", plan["message"])

    def test_missing_cloud_file_is_refused(self):
        cloud = [f for f in self.cloud
                 if f["name"] not in ("alpha.aaaaaaaa.zip", "beta.bbbbbbbb.zip")]
        plan = build_plan(self.entries, cloud, preset="p",
                          version="v1", generation=1)
        self.assertFalse(plan["ok"])
        self.assertEqual(sorted(plan["missing"]), ["alpha.zip", "beta.zip"])

    def test_duplicate_cloud_file_is_refused(self):
        cloud = self.cloud + [{"name": "alpha.aaaaaaaa(1).zip", "id": 4,
                               "size": "5 B"}]
        plan = build_plan(self.entries, cloud, preset="p",
                          version="v1", generation=1)
        self.assertFalse(plan["ok"])
        self.assertEqual(plan["duplicates"], ["alpha.aaaaaaaa(1).zip"])

    def test_manifest_copy_names_are_recognized(self):
        self.assertTrue(is_manifest_name("_pulses_manifest(1).cfg"))
        self.assertTrue(is_manifest_name("_pulses_manifest（1）.txt"))
        self.assertTrue(is_manifest_name("_pulses_manifest.cfg(1)"))
        cloud = self.cloud + [{"name": "_pulses_manifest(1).cfg", "id": 8,
                               "size": "1 K"}]
        plan = build_plan(self.entries, cloud, preset="p", version="v1",
                          generation=1)
        self.assertTrue(plan["ok"], plan)

    def test_normalize_variants(self):
        self.assertEqual(normalize_cloud_name("a.1a2b3c4d.zip"), "a.zip")
        self.assertEqual(normalize_cloud_name("a.1a2b3c4d(1).zip"), "a.zip")
        self.assertEqual(normalize_cloud_name("a.pulses.zip"), "a.zip")


class DuplicateManifestTest(unittest.TestCase):
    def test_picks_valid_highest_generation(self):
        with tempfile.TemporaryDirectory() as temp:
            service = OnlineService(Path(temp) / "db", app_version="3.3.13")

            def dump(generation):
                return manifest_mod.dumps(
                    {"schema": 2, "name": "p", "version": "v1",
                     "generation": generation, "files": []},
                    fmt="cfg").encode()

            class FakeShare:
                def find_manifests(self):
                    return [{"name": MANIFEST_NAME, "file_id": "old"},
                            {"name": MANIFEST_NAME, "file_id": "new"}]

                def fetch_bytes(self, file_id, raw_id=None, limit=0):
                    return b"{broken" if file_id == "old" else dump(7)

            data = service._fetch_manifest(FakeShare())
            self.assertEqual(data["generation"], 7)


class RepairIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        self.root = base / "dev" / "测试预设"
        self.root.mkdir(parents=True)
        make_zip(self.root / "alpha.zip", b"alpha")
        write(self.root / "readme.txt", b"hello")
        self.server = MockLanzouAccount("123456", "secret")
        self.server.start()
        self.service = OnlineService(base / "db", app_version="3.3.13",
                                     account_base=self.server.base)
        self.service.login("123456", "secret")
        self.service.set_cloud_path("测试预设", "/PulsesSwap/测试预设")
        self.ref = PresetRef("测试预设", str(self.root), str(self.root))

    def tearDown(self):
        self.server.stop()
        self.temp.cleanup()

    def _folder(self):
        return self.server.folder_id("测试预设",
                                     self.server.folder_id("PulsesSwap"))

    def _corrupt(self):
        folder = self._folder()
        for info in self.server.state.files.values():
            if info["folder"] == folder and is_manifest_name(info["name"]):
                info["data"] = b"{broken manifest"

    def test_repair_uploads_only_manifest_and_restores_check(self):
        plan = self.service.publish_plan(self.ref)
        first = self.service.publish(self.ref, plan, diff.selection_of(plan),
                                     version="v1.0.0")
        self.assertTrue(first.ok, first.failed)
        self._corrupt()
        before = set(self.server.files_in(self._folder()))
        uploads_before = len(self.server.state.uploads)

        plan = self.service.repair_manifest_plan(self.ref)
        self.assertTrue(plan["ok"], plan)
        out = self.service.repair_manifest(self.ref)
        self.assertTrue(out["ok"])
        after = set(self.server.files_in(self._folder()))
        self.assertEqual({name for name in after if not is_manifest_name(name)},
                         {name for name in before if not is_manifest_name(name)})
        self.assertEqual(len([name for name in after if is_manifest_name(name)]), 1)
        new_uploads = self.server.state.uploads[uploads_before:]
        self.assertTrue(all("manifest" in name for name in new_uploads),
                        new_uploads)
        self.assertEqual(self.service.check(self.ref, role="developer").summary(),
                         "一致 2")
        self.assertTrue(any(h.get("action") == "repair"
                            for h in self.service.publish_history("测试预设")))

    def test_repair_refuses_changed_local_after_confirmation(self):
        plan = self.service.publish_plan(self.ref)
        self.assertTrue(self.service.publish(
            self.ref, plan, diff.selection_of(plan), version="v1.0.0").ok)
        self._corrupt()
        check = self.service.repair_manifest_plan(self.ref)
        self.assertTrue(check["ok"], check)
        write(self.root / "readme.txt", b"changed after confirmation")
        with self.assertRaises(SourceError):
            self.service.repair_manifest(self.ref)

    def test_repair_refuses_when_cloud_has_extra_file(self):
        plan = self.service.publish_plan(self.ref)
        self.assertTrue(self.service.publish(
            self.ref, plan, diff.selection_of(plan), version="v1.0.0").ok)
        self._corrupt()
        self.server.state.create_file("rogue.zip", self._folder(), b"x")
        plan = self.service.repair_manifest_plan(self.ref)
        self.assertFalse(plan["ok"])
        with self.assertRaises(SourceError):
            self.service.repair_manifest(self.ref)


if __name__ == "__main__":
    unittest.main()
