import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from online import diff, hashing
from online.errors import NetworkError
from online.publisher import ManifestUncertain, Publisher
from online.provider_lanzou_account import LanzouAccount
from mock_lanzou_account import MockLanzouAccount
from pulses import themes
from online.service import OnlineService, PresetRef


class _ManifestNetworkOnce:
    def __init__(self, account):
        self.account = account
        self.failed = False
        self.list_failed = False

    def __getattr__(self, name):
        return getattr(self.account, name)

    def upload(self, path, folder_id=-1, **kwargs):
        name = Path(path).name
        if name.startswith("_pulses_manifest"):
            self.manifest_count = getattr(self, "manifest_count", 0) + 1
            if self.manifest_count == 2 and not self.failed:
                self.failed = True
                self.account.upload(path, folder_id, **kwargs)
                raise NetworkError("manifest response lost")
        return self.account.upload(path, folder_id, **kwargs)

    def list_files(self, folder_id=-1):
        if self.failed and not self.list_failed:
            self.list_failed = True
            raise NetworkError("listing unavailable")
        return self.account.list_files(folder_id)


class TransactionGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.root = self.base / "dev" / "预设"
        self.root.mkdir(parents=True)
        with zipfile.ZipFile(self.root / "alpha.zip", "w") as archive:
            archive.writestr("pack.json", '{"a":1}')
        self.server = MockLanzouAccount("123456", "secret")
        self.server.start()
        self.account = LanzouAccount(base=self.server.base)
        self.account.login("123456", "secret")
        self.folder = self.account.ensure_path("/PulsesSwap/预设")

    def tearDown(self):
        self.server.stop()
        self.temp.cleanup()

    def test_uncertain_manifest_keeps_uploaded_gunpack(self):
        entries = hashing.scan_local(str(self.root))
        plan = diff.compare(entries, {"files": []}, role="developer")
        publisher = Publisher(_ManifestNetworkOnce(self.account),
                              str(self.base / "staging"), str(self.root))
        result = publisher.publish(
            folder_id=self.folder, plan=plan, entries=entries,
            selection=diff.selection_of(plan), version="v1")
        self.assertFalse(result.ok)
        self.assertTrue(result.uncertain)
        files = self.server.files_in(self.folder)
        self.assertTrue(any(name.startswith("alpha") for name in files),
                        "结果未确认时不能删除本次上传的枪包")

    def test_theme_raw_bytes_are_installed_verbatim(self):
        db = self.base / "player_db"
        service = OnlineService(db, app_version="3.4.2",
                                account_base=self.server.base)
        root = self.base / "player" / "预设"
        root.mkdir(parents=True)
        data = themes.empty("预设")
        data["themes"] = [themes.create_theme("A", ["alpha.zip"])]
        data["revision"] = 1
        data["index_sha256"] = themes.checksum(data)
        raw = json.dumps(data, ensure_ascii=False, indent=4).encode("utf-8")
        plan = diff.Plan(role="player")
        plan.theme_changed = True
        plan.theme_cloud = themes.load_bytes(raw, preset="预设",
                                             gunpacks={"alpha.zip": {}})
        plan.theme_cloud_raw = raw
        with open(root / "alpha.zip", "wb") as handle:
            handle.write(b"x")
        result = __import__("online.service", fromlist=["SyncResult"]).SyncResult()
        service._install_theme(PresetRef("预设", str(root), str(root)), plan, result)
        self.assertTrue(result.theme_installed, result.theme_error)
        self.assertEqual((root / themes.FILENAME).read_bytes(), raw,
                         "必须安装云端已校验的原始字节，不能重新格式化")


if __name__ == "__main__":
    unittest.main()
