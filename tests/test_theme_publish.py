import hashlib
import json
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from mock_lanzou_account import MockLanzouAccount
from online import diff
from online.manifest import loads
from online.provider_lanzou import MANIFEST_NAME
from online.service import OnlineService, PresetRef
from pulses import themes

MANIFEST = MANIFEST_NAME


def make_zip(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("pack.json", payload)


class ThemePublishTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        self.dev_db = base / "dev_db"
        self.dev_root = base / "dev" / "预设"
        self.dev_root.mkdir(parents=True)
        make_zip(self.dev_root / "alpha.zip", b'{"a":1}')
        make_zip(self.dev_root / "beta.zip", b'{"b":2}')
        data = themes.empty("预设")
        data["themes"] = [
            themes.create_theme("现代", ["alpha.zip", "beta.zip"], "全部"),
        ]
        themes.save(self.dev_root / themes.FILENAME, data, preset="预设",
                    gunpacks={"alpha.zip": {}, "beta.zip": {}})
        self.account = MockLanzouAccount("123456", "secret")
        self.account.start()
        self.dev = OnlineService(self.dev_db, app_version="3.4.0",
                                 account_base=self.account.base)
        self.dev.login("123456", "secret")
        self.dev.set_cloud_path("预设", "/PulsesSwap/预设")
        self.ref = PresetRef("预设", str(self.dev_root), str(self.dev_root))

    def tearDown(self):
        self.account.stop()
        self.temp.cleanup()

    def _publish(self, version="v1.0.0"):
        plan = self.dev.publish_plan(self.ref)
        result = self.dev.publish(self.ref, plan, diff.selection_of(plan),
                                  version=version, notes="test")
        self.assertTrue(result.ok, result.failed)
        return plan, result

    def test_publish_theme_index_and_manifest_ref(self):
        plan, result = self._publish()
        self.assertTrue(plan.theme_changed)
        self.assertTrue(result.manifest.get("theme_index"))
        ref = result.manifest["theme_index"]
        folder = self.account.folder_id("预设", self.account.folder_id("PulsesSwap"))
        files = self.account.files_in(folder)
        self.assertIn(ref["path"], files)
        self.assertEqual(hashlib.sha256(files[ref["path"]]).hexdigest(), ref["sha256"])

    def test_theme_only_change_publishes_without_gun_reupload(self):
        self._publish("v1.0.0")
        data = themes.load(self.dev_root / themes.FILENAME, preset="预设",
                           gunpacks={"alpha.zip": {}, "beta.zip": {}})
        data["themes"][0]["description"] = "只改说明"
        themes.save(self.dev_root / themes.FILENAME, data, preset="预设",
                    gunpacks={"alpha.zip": {}, "beta.zip": {}})
        plan = self.dev.publish_plan(self.ref)
        self.assertEqual(plan.count_of(diff.UPLOAD), 0)
        self.assertTrue(plan.theme_changed)
        result = self.dev.publish(self.ref, plan, [], version="v1.0.1",
                                  notes="主题更新")
        self.assertTrue(result.ok, result.failed)
        self.assertEqual(result.uploaded, [])
        self.assertEqual(result.version, "v1.0.1")
        self.assertTrue(result.manifest.get("theme_index"))

    def test_player_sync_installs_theme_index(self):
        _, result = self._publish("v1.0.0")
        player_db = Path(self.temp.name) / "player_db"
        player_root = Path(self.temp.name) / "player" / "预设"
        player_root.mkdir(parents=True)
        player = OnlineService(player_db, app_version="3.4.0",
                               account_base=self.account.base)
        player.bind("预设", result.share_url, result.share_password)
        ref = PresetRef("预设", str(player_root), str(player_root))
        plan = player.check(ref)
        self.assertTrue(plan.theme_changed)
        self.assertFalse(plan.blocked)
        selection = [item.path for item in plan.items
                     if item.action in (diff.DOWNLOAD, diff.REPAIR)]
        out = player.sync(ref, plan, selection)
        self.assertTrue(out.ok, out.failed)
        self.assertTrue(out.theme_installed)
        local = themes.load(player_root / themes.FILENAME, preset="预设",
                            gunpacks={"alpha.zip": {}, "beta.zip": {}})
        self.assertEqual(local["themes"][0]["name"], "现代")

    def test_player_theme_only_update_and_delete(self):
        _, first = self._publish("v1.0.0")
        player_db = Path(self.temp.name) / "player_db3"
        player_root = Path(self.temp.name) / "player3" / "预设"
        player_root.mkdir(parents=True)
        player = OnlineService(player_db, app_version="3.4.0",
                               account_base=self.account.base)
        player.bind("预设", first.share_url, first.share_password)
        ref = PresetRef("预设", str(player_root), str(player_root))
        plan = player.check(ref)
        selection = [item.path for item in plan.items
                     if item.action in (diff.DOWNLOAD, diff.REPAIR)]
        self.assertTrue(player.sync(ref, plan, selection).ok)

        # 只改主题说明：玩家检查应只看到主题变化，且没有枪包可下载。
        data = themes.load(self.dev_root / themes.FILENAME, preset="预设",
                           gunpacks={"alpha.zip": {}, "beta.zip": {}})
        data["themes"][0]["description"] = "只改说明"
        themes.save(self.dev_root / themes.FILENAME, data, preset="预设",
                    gunpacks={"alpha.zip": {}, "beta.zip": {}})
        plan = self.dev.publish_plan(self.ref)
        result = self.dev.publish(self.ref, plan, [], version="v1.0.1")
        self.assertTrue(result.ok, result.failed)
        plan = player.check(ref)
        self.assertTrue(plan.theme_changed)
        self.assertFalse(plan.has_changes)
        out = player.sync(ref, plan, [])
        self.assertTrue(out.ok, out.failed)
        self.assertTrue(out.theme_installed)
        again = player.check(ref)
        self.assertFalse(again.theme_changed, "相同主题不应每次判更新")

        # 开发者删掉主题索引：玩家同步空选择也必须移除本地索引。
        (self.dev_root / themes.FILENAME).unlink()
        plan = self.dev.publish_plan(self.ref)
        self.assertTrue(plan.theme_removed)
        result = self.dev.publish(self.ref, plan, [], version="v1.0.2")
        self.assertTrue(result.ok, result.failed)
        plan = player.check(ref)
        self.assertTrue(plan.theme_removed)
        out = player.sync(ref, plan, [])
        self.assertTrue(out.ok, out.failed)
        self.assertTrue(out.theme_removed)
        self.assertFalse((player_root / themes.FILENAME).exists())

    def test_bad_theme_checksum_blocks_player(self):
        _, result = self._publish("v1.0.0")
        folder = self.account.folder_id("预设", self.account.folder_id("PulsesSwap"))
        ref = result.manifest["theme_index"]
        # 篡改分享服务里的主题文件但保留 manifest 引用
        share = self.account.share_server(folder)
        self.assertIsNotNone(share)
        share.state.files[ref["path"]] = (
            b'{"format":"pulses-themes","schema":1,"themes":[]}')
        player_db = Path(self.temp.name) / "player_db2"
        player_root = Path(self.temp.name) / "player2" / "预设"
        player_root.mkdir(parents=True)
        player = OnlineService(player_db, app_version="3.4.0",
                               account_base=self.account.base)
        player.bind("预设", result.share_url, result.share_password)
        plan = player.check(PresetRef("预设", str(player_root), str(player_root)))
        self.assertTrue(plan.theme_error)
        self.assertTrue(plan.blocked)


if __name__ == "__main__":
    unittest.main()
