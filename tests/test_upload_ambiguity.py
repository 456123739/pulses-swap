import tempfile
import unittest
import zipfile
from pathlib import Path

from online import diff, hashing
from online.errors import NetworkError
from online.publisher import Publisher
from mock_lanzou_account import MockLanzouAccount
from online.provider_lanzou_account import LanzouAccount


class _AmbiguousAccount:
    """第一次上传真实写入后抛超时，模拟“请求成功但响应丢失”。"""

    def __init__(self, account):
        self.account = account
        self.failed_once = False

    def __getattr__(self, name):
        return getattr(self.account, name)

    def upload(self, file_path, folder_id=-1, **kwargs):
        if not self.failed_once and str(file_path).endswith(".zip"):
            self.failed_once = True
            info = self.account.upload(file_path, folder_id, **kwargs)
            raise NetworkError("timeout after write")
        return self.account.upload(file_path, folder_id, **kwargs)

    def list_files(self, folder_id=-1):
        return self.account.list_files(folder_id)


class UploadAmbiguityTests(unittest.TestCase):
    def test_timeout_after_write_is_adopted_not_retried(self):
        temp = tempfile.TemporaryDirectory()
        base = Path(temp.name)
        root = base / "dev" / "预设"
        root.mkdir(parents=True)
        target = root / "alpha.zip"
        with zipfile.ZipFile(target, "w") as archive:
            archive.writestr("pack.json", '{"a":1}')
        server = MockLanzouAccount("123456", "secret")
        server.start()
        try:
            account = LanzouAccount(base=server.base)
            account.login("123456", "secret")
            folder = account.ensure_path("/PulsesSwap/预设")
            entries = hashing.scan_local(str(root))
            plan = diff.compare(entries, {"files": []}, role="developer")
            publisher = Publisher(_AmbiguousAccount(account),
                                  str(base / "staging"), str(root), log=print)
            orig_verify = publisher._verify_remote_candidate
            def verify(folder, row, expected):
                out = orig_verify(folder, row, expected)
                print("VERIFY", row, expected, out)
                return out
            publisher._verify_remote_candidate = verify
            result = publisher.publish(
                folder_id=folder, plan=plan, entries=entries,
                selection=diff.selection_of(plan), version="v1")
            self.assertTrue(result.ok, result.failed)
            files = server.files_in(folder)
            self.assertEqual(len([name for name in files if name.startswith("alpha")]), 1,
                             "超时重试不应生成第二个同名文件")
        finally:
            server.stop()
            temp.cleanup()


if __name__ == "__main__":
    unittest.main()


class _ManifestAmbiguousAccount(_AmbiguousAccount):
    def __init__(self, account):
        super().__init__(account)
        self.manifest_failed = False

    def upload(self, file_path, folder_id=-1, **kwargs):
        name = Path(file_path).name
        if name.startswith("_pulses_manifest") and not self.manifest_failed:
            self.manifest_failed = True
            info = self.account.upload(file_path, folder_id, **kwargs)
            raise NetworkError("manifest timeout after write")
        return super().upload(file_path, folder_id, **kwargs)


class ManifestAmbiguityTests(unittest.TestCase):
    def test_manifest_timeout_after_write_is_confirmed(self):
        temp = tempfile.TemporaryDirectory()
        base = Path(temp.name)
        root = base / "dev" / "预设"
        root.mkdir(parents=True)
        with zipfile.ZipFile(root / "alpha.zip", "w") as archive:
            archive.writestr("pack.json", '{"a":1}')
        server = MockLanzouAccount("123456", "secret")
        server.start()
        try:
            account = LanzouAccount(base=server.base)
            account.login("123456", "secret")
            folder = account.ensure_path("/PulsesSwap/预设")
            entries = hashing.scan_local(str(root))
            plan = diff.compare(entries, {"files": []}, role="developer")
            publisher = Publisher(_ManifestAmbiguousAccount(account),
                                  str(base / "staging"), str(root))
            result = publisher.publish(
                folder_id=folder, plan=plan, entries=entries,
                selection=diff.selection_of(plan), version="v1")
            self.assertTrue(result.ok, result.failed)
            files = server.files_in(folder)
            self.assertEqual(len({n for n in files if n.startswith("alpha")}), 1)
            self.assertEqual(len({n for n in files if n.startswith("_pulses_manifest")}), 1)
        finally:
            server.stop()
            temp.cleanup()
