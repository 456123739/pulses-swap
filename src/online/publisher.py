"""
发布器：把本地预设同步到云端。

顺序很重要——**manifest 永远最后传**：

    ① 逐级确保文件夹存在
    ② 删除云端多余（可选）
    ③ 逐个上传变化的文件（文件夹型先打包）
    ④ 全部成功后才上传新 manifest（generation + 1）
    ⑤ 取分享链接

任何一步失败都不传 manifest，线上仍然是完整的旧版本；玩家不会看到半新半旧。
"""
from __future__ import annotations

import os
import shutil
import time
from dataclasses import dataclass, field

from . import diff, hashing, packing
from .errors import CancelledError, NetworkError, OnlineError, SourceError
from .manifest import normalize
from .provider_lanzou import (LEGACY_MANIFEST_NAMES, MANIFEST_NAMES,
                              MANIFEST_NAME, format_size, is_manifest_name)
from .provider_lanzou_account import is_allowed_upload


def _size_to_bytes(text) -> int:
    raw = str(text or "").strip().lower().replace(" ", "")
    units = {"b": 1, "k": 1024, "kb": 1024, "m": 1024 ** 2,
             "mb": 1024 ** 2, "g": 1024 ** 3, "gb": 1024 ** 3}
    for suffix in ("gb", "mb", "kb", "b"):
        if raw.endswith(suffix):
            try:
                return int(float(raw[:-len(suffix)]) * units[suffix])
            except ValueError:
                return 0
    try:
        return int(float(raw))
    except ValueError:
        return 0


def cloud_name_for(entry: dict, name: str | None = None) -> str:
    """给每次上传一个带内容指纹的唯一云端文件名。

    蓝奏对同名文件既可能改名、也可能直接存成两条同名记录；只用原文件名
    会让玩家下到旧的那一条。带 sha 的名字永远唯一，manifest 指向它。
    """
    name = str(name or entry.get("path") or "upload.bin")
    digest = str(entry.get("sha256") or "")[:8].lower()
    stem, ext = os.path.splitext(name)
    if digest:
        return f"{stem}.{digest}{ext}"
    return f"{stem}.pulses{ext}"


class ManifestUncertain(SourceError):
    """manifest 请求结果未知：可能已生效，绝不能按失败回滚枪包。"""


@dataclass
class PublishResult:
    ok: bool = False
    version: str = ""
    generation: int = 0
    uploaded: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    bytes_uploaded: int = 0
    share_url: str = ""
    share_password: str = ""
    cancelled: bool = False
    uncertain: bool = False
    manifest: dict = field(default_factory=dict)

    def summary(self) -> str:
        bits = []
        if self.uploaded:
            bits.append(f"上传 {len(self.uploaded)}")
        if self.deleted:
            bits.append(f"删除云端 {len(self.deleted)}")
        if self.failed:
            bits.append(f"失败 {len(self.failed)}")
        return " · ".join(bits) or "没有变化"


class Publisher:
    """用已登录的账号把差异推到云端。"""

    def __init__(self, account, staging_dir: str, local_root: str, *,
                 log=None, cancel=None):
        self.account = account
        self.staging_dir = os.path.abspath(staging_dir)
        self.local_root = os.path.abspath(local_root)
        self.log = log
        self.cancel = cancel

    # ------------------------------------------------------------------
    def _log(self, message: str, level: str = "INFO", **kwargs) -> None:
        if not self.log:
            return
        try:
            self.log(message, level, **kwargs)
            return
        except TypeError:
            pass
        try:
            self.log(message, level)
            return
        except TypeError:
            pass
        try:
            self.log(message)
        except Exception:
            pass

    def _cancelled(self) -> bool:
        return bool(self.cancel and self.cancel())

    def _check_cancel(self) -> None:
        if self._cancelled():
            raise CancelledError("发布已取消")

    # ------------------------------------------------------------------
    def publish(self, *, folder_id: int, plan: diff.Plan, entries: list[dict],
                selection, version: str, notes: str = "", min_app: str = "",
                previous_generation: int = 0, name: str = "",
                previous_manifest: dict | None = None,
                theme_index: dict | None = None,
                preserve_theme: bool = False,
                on_item=None, on_progress=None) -> PublishResult:
        """安全发布：只上传 → 换 manifest → 最后清理不再引用的旧文件。

        蓝奏遇到同名文件会自动改名，所以上传后把**实际文件名**写进 manifest
        的 ``cloud`` 字段。这样上传失败/取消时旧 manifest 和旧文件都完好，
        玩家不会看到“manifest 引用了已被删掉的文件”这种线上事故。
        """
        result = PublishResult(version=str(version or ""),
                               generation=int(previous_generation) + 1)
        items = plan.selected_items(selection)
        uploads = [i for i in items if i.action == diff.UPLOAD]
        deletes = [i for i in items if i.action == diff.DELETE_CLOUD]

        os.makedirs(self.staging_dir, exist_ok=True)
        pack_dir = os.path.join(self.staging_dir, "pack")
        shutil.rmtree(pack_dir, ignore_errors=True)
        os.makedirs(pack_dir, exist_ok=True)

        try:
            cloud_list = self.account.list_files(folder_id)
            cloud_files = {f["name"].lower(): f for f in cloud_list}
        except OnlineError as exc:
            result.failed.append(("", str(exc)))
            return result

        self._batch_initial_ids = {str(row.get("id")) for row in cloud_list
                                   if row.get("id") is not None}
        self._log(f"云端目录已有 {len(cloud_list)} 个文件", "INFO", verbose=True)
        total_bytes = sum(int(i.size or 0) for i in uploads)
        self._log(f"本次计划上传 {len(uploads)} 个、删除 {len(deletes)} 个，"
                  f"共 {format_size(total_bytes)}", "INFO")
        self._log(
            f"批量上传：{len(uploads)} 个文件，单会话提交，manifest 最后写入",
            "INFO", verbose=True)

        # 云端还没有 manifest：先把初始 manifest（generation 0、空文件表）放上去，
        # 让“初始化”是一个真实存在的状态，而不是等最后一步才出现。
        # 只有空目录（真正首次上传）才写初始 manifest；目录里已有文件但缺
        # manifest 时不能凭空生成空表，否则会把旧文件误判成“云端多余”。
        if not cloud_list:
            self._log("云端没有 manifest：生成初始 manifest…", "INFO")
            try:
                initial = normalize({
                    "name": name or plan.cloud_name,
                    "version": str(version or "v1.0.0"),
                    "generation": 0,
                    "min_app": min_app,
                    "notes": "初始化",
                    "files": [],
                })
                previous_manifest = self._upload_manifest(
                    initial, folder_id, pack_dir, cloud_files,
                    previous_manifest=None, cloud_list=cloud_list)
                self._log("初始 manifest 已写入云端（generation 0）", "SUCCESS")
            except (OnlineError, OSError) as exc:
                result.failed.append((MANIFEST_NAME, str(exc)))
                self._log(f"初始化清单失败，已停止上传：{exc}", "ERROR")
                return result
        done_bytes = 0
        packed: dict[str, int] = {}
        uploaded_names: dict[str, str] = {}
        uploaded_meta: dict[str, dict] = {}
        uploaded_ids: list = []

        try:
            for index, item in enumerate(uploads, start=1):
                self._check_cancel()
                if on_item is not None:
                    on_item(index, len(uploads), item.path, "start")
                try:
                    uploaded = self._upload_one_with_retry(
                        item, folder_id, pack_dir, done_bytes, total_bytes,
                        on_progress)
                    key = item.path.lower()
                    uploaded_names[key] = uploaded["name"]
                    packed[key] = uploaded["size"]
                    uploaded_meta[key] = uploaded
                    if uploaded.get("id"):
                        uploaded_ids.append(uploaded["id"])
                    result.uploaded.append(item.path)
                    result.bytes_uploaded += uploaded["size"]
                    cloud_files[str(uploaded["name"]).lower()] = uploaded
                    self._log(f"已上传 {item.path}（{format_size(uploaded['size'])}）",
                              "SUCCESS")
                    phase = "done"
                except CancelledError:
                    raise
                except OnlineError as exc:
                    result.failed.append((item.path, str(exc)))
                    self._log(f"上传失败 {item.path}：{exc}", "ERROR")
                    phase = "error"
                except OSError as exc:
                    result.failed.append((item.path, str(exc)))
                    self._log(f"上传失败 {item.path}：{exc}", "ERROR")
                    phase = "error"
                done_bytes += int(item.size or 0)
                if on_item is not None:
                    on_item(index, len(uploads), item.path, phase)
                # 真实网盘对短时间连续上传敏感；给下一次请求留出间隔。
                if index < len(uploads):
                    self._check_cancel()
                    time.sleep(0.35)
                if on_progress is not None:
                    on_progress(done_bytes, total_bytes, item.path)
        except CancelledError:
            # 取消：已经传上去的新文件没人引用，删掉，旧版本原样保留
            self._drop_uploads(uploaded_ids)
            raise

        if result.failed:
            # 不换 manifest；把这次新传的文件清掉，线上保持完整旧版
            self._drop_uploads(uploaded_ids)
            self._log("有文件上传失败，本次不更新云端 manifest（线上保持旧版）",
                      "WARNING")
            return result

        theme_ref = None
        if preserve_theme:
            existing_ref = ((previous_manifest or {}).get("theme_index") or None)
            existing_path = str((existing_ref or {}).get("path") or "").lower()
            if existing_path and existing_path in cloud_files:
                # 云端索引文件确实存在才复用；否则继续上传本地副本自愈。
                theme_ref = existing_ref
                theme_index = None
        if theme_index:
            self._check_cancel()
            theme_name = str(theme_index.get("path") or "")
            theme_data = theme_index.get("data") or b""
            if not theme_name or not theme_data:
                result.failed.append(("_pulses_themes", "主题索引内容为空"))
                self._drop_uploads(uploaded_ids)
                return result
            theme_path = os.path.join(pack_dir, theme_name)
            try:
                with open(theme_path, "wb") as handle:
                    handle.write(theme_data)
                    handle.flush()
                    os.fsync(handle.fileno())
                self._log(f"上传主题包索引 {theme_name}…", "INFO")
                info = self.account.upload(theme_path, folder_id)
                uploaded_ids.append(info.get("id"))
                returned = str(info.get("name") or "")
                if returned.lower() != theme_name.lower():
                    result.failed.append((theme_name, "主题索引被网盘改名"))
                    self._drop_uploads(uploaded_ids)
                    return result
                theme_ref = dict(theme_index.get("ref") or {})
                theme_ref["path"] = returned or theme_name
            except (OnlineError, OSError) as exc:
                result.failed.append((theme_name or "_pulses_themes", str(exc)))
                self._drop_uploads(uploaded_ids)
                self._log(f"主题索引上传失败，已停止发布：{exc}", "ERROR")
                return result

        try:
            self._check_cancel()
        except CancelledError:
            self._drop_uploads(uploaded_ids)
            raise
        self._log(f"生成 manifest：{len(entries)} 个条目", "INFO")
        try:
            files = self._build_files(entries, plan, packed, uploaded_names,
                                      {i.path.lower() for i in deletes},
                                      uploaded_meta=uploaded_meta)
            manifest_data = {
                "name": name or plan.cloud_name,
                "version": result.version,
                "generation": result.generation,
                "min_app": min_app,
                "notes": notes,
                "files": files,
            }
            if theme_ref:
                manifest_data["theme_index"] = theme_ref
            manifest = normalize(manifest_data)
        except OnlineError as exc:
            result.failed.append((MANIFEST_NAME, str(exc)))
            self._drop_uploads(uploaded_ids)
            return result

        self._log(f"上传 manifest（generation {result.generation}）…", "INFO")
        try:
            saved_manifest = self._upload_manifest(
                manifest, folder_id, pack_dir, cloud_files,
                previous_manifest=previous_manifest, cloud_list=cloud_list)
        except ManifestUncertain as exc:
            # 不能删本次上传：新清单可能已引用它们。
            result.failed.append((MANIFEST_NAME, str(exc)))
            result.uncertain = True
            self._log(
                "manifest 结果未确认：本次上传的枪包已保留，请稍后重新检查再发布",
                "ERROR")
            return result
        except (OnlineError, OSError) as exc:
            result.failed.append((MANIFEST_NAME, str(exc)))
            self._log(f"上传 manifest 失败，旧 manifest 保持可用：{exc}", "ERROR")
            self._drop_uploads(uploaded_ids)
            return result

        # manifest 已提交：现在可以安全清理不再被引用的旧文件
        self._delete_stale(cloud_list, uploaded_ids, previous_manifest,
                           files, deletes, result, theme_ref=theme_ref)

        self._log("获取分享链接…", "INFO", verbose=True)
        try:
            share = self.account.folder_share(folder_id)
            result.share_url = share.get("url", "")
            result.share_password = share.get("password", "")
        except OnlineError as exc:
            self._log(f"取分享链接失败：{exc}", "WARNING")

        result.manifest = saved_manifest or manifest
        result.ok = True
        self._log(f"发布完成：v{result.version}（generation "
                  f"{result.generation}，{len(files)} 个文件）", "SUCCESS")
        return result

    def repair_manifest(self, folder_id: int, manifest: dict,
                        cloud_files: list[dict]) -> dict:
        """只上传一份重建的 manifest，不碰任何枪包文件。

        旧清单可能已经损坏到无法解析，所以不读取旧内容；先写一份
        ``_pulses_manifest.txt`` 作为过渡备份，再换 ``_pulses_manifest.cfg``。
        """
        from .manifest import save
        pack_dir = os.path.join(self.staging_dir, "repair")
        shutil.rmtree(pack_dir, ignore_errors=True)
        os.makedirs(pack_dir, exist_ok=True)
        try:
            target = os.path.join(pack_dir, MANIFEST_NAME)
            saved = save(manifest, target)
            mapping = {str(f.get("name") or "").lower(): f
                       for f in cloud_files if f.get("name")}
            # previous 传新清单本身：换成 .txt 备份，失败时仍能让玩家读到。
            self._upload_manifest(saved, folder_id, pack_dir, mapping,
                                  previous_manifest=saved,
                                  cloud_list=cloud_files)
            return saved
        finally:
            shutil.rmtree(pack_dir, ignore_errors=True)

    def _drop_uploads(self, ids) -> None:
        """清掉本次已上传但还没被 manifest 引用的文件（失败/取消时）。"""
        for file_id in ids:
            try:
                self.account.delete_file(file_id)
            except OnlineError as exc:
                self._log(f"清理未引用的上传文件失败：{exc}", "WARNING")

    def _delete_stale(self, cloud_list: list[dict], uploaded_ids,
                      previous_manifest, files: list[dict], deletes,
                      result, theme_ref: dict | None = None) -> None:
        """manifest 提交后，删掉旧版本留下的文件（按 id 删，能清掉同名重复）。

        只动「旧 manifest 引用过的名字 / 本次删掉的名字 / 本次上传的原始名字」，
        用户在文件夹里放的其它文件不会被误删。
        """
        keep = {str(f.get("cloud") or f.get("path") or "").lower()
                for f in files}
        keep.update(name.lower() for name in MANIFEST_NAMES)
        if theme_ref and theme_ref.get("path"):
            keep.add(str(theme_ref["path"]).lower())
        old_names = set()
        previous_theme = (previous_manifest or {}).get("theme_index") or {}
        if previous_theme.get("path"):
            old_names.add(str(previous_theme["path"]).lower())
        for old in (previous_manifest or {}).get("files") or []:
            old_names.add(str(old.get("cloud") or old.get("path") or "").lower())
        for item in deletes:
            entry = item.cloud or {}
            old_names.add(str(entry.get("cloud") or entry.get("path")
                              or item.path).lower())
        uploaded_ids = set(uploaded_ids or [])
        seen = set()
        for f in cloud_list:
            file_id = f.get("id")
            name = str(f.get("name") or "")
            low = name.lower()
            if file_id in uploaded_ids or low in keep or low not in old_names:
                continue
            if file_id in seen:
                continue
            seen.add(file_id)
            try:
                if self.account.delete_file(file_id):
                    result.deleted.append(name)
            except OnlineError as exc:
                self._log(f"清理旧文件 {name} 失败：{exc}", "WARNING")

    # ------------------------------------------------------------------
    def _cloud_name_for(self, entry: dict, name: str) -> str:
        return cloud_name_for(entry, name)

    def _upload_one_with_retry(self, item: diff.DiffItem, folder_id: int,
                               pack_dir: str, base_done: int,
                               total_bytes: int, on_progress) -> dict:
        """单会话批量上传的一项：失败按指数退避重试，不重新登录。

        蓝奏没有多文件请求入口（真实探测确认）。请求超时并不代表服务端没
        写入；重试前先列目录，发现同名同大小的候选就接管它，绝不重复上传
        留下无法清理的孤儿文件。
        """
        last_error = None
        for attempt in range(3):
            self._check_cancel()
            try:
                return self._upload_one(item, folder_id, pack_dir,
                                        base_done, total_bytes, on_progress)
            except (CancelledError, KeyboardInterrupt):
                raise
            except (NetworkError, SourceError, OSError) as exc:
                last_error = exc
                text = str(exc)
                retryable = isinstance(exc, NetworkError) or any(
                    key in text for key in ("请刷新", "频繁", "稍后", "超时",
                                            "timed out", "timeout"))
                adopted = (self._adopt_uploaded_candidate(
                    item, folder_id, pack_dir)
                    if isinstance(exc, NetworkError) else None)
                if adopted is not None:
                    self._log(
                        f"上传响应不确定，但云端已有同名文件，已接管：{adopted['name']}",
                        "WARNING")
                    return adopted
                if attempt >= 2 or not retryable:
                    raise
                wait = 3.0 * (2 ** attempt)
                self._log(
                    f"批量上传遇到临时失败，{wait:.0f}s 后重试 "
                    f"{item.path}（{attempt + 1}/2）：{exc}", "WARNING")
                end = time.monotonic() + wait
                while time.monotonic() < end:
                    self._check_cancel()
                    time.sleep(min(0.4, max(0.0, end - time.monotonic())))
        raise last_error or SourceError("批量上传失败")

    def _adopt_uploaded_candidate(self, item: diff.DiffItem,
                                  folder_id: int, pack_dir: str) -> dict | None:
        """超时重试前先看服务端是否已经收到了这个文件。

        蓝奏同名会自动改名（``name (1).zip`` 等），所以按“期望文件名前缀 +
        大小”找候选；只接管大小完全一致的文件，避免把别人的文件当成本次上传。
        """
        entry = item.local or {}
        expected_name = str(self._cloud_name_for(entry, item.path))
        try:
            listing = self.account.list_files(folder_id)
        except OnlineError:
            return None
        stem = os.path.splitext(expected_name)[0]
        expected_size = int(item.size or 0)
        packed_sha256 = str(entry.get("packed_sha256") or "").lower()
        if not packed_sha256:
            try:
                packed_path = self._prepare_upload(entry, pack_dir, expected_name)
                packed_sha256 = hashing.sha256_file(packed_path,
                                                    should_stop=self.cancel)
            except (OSError, SourceError):
                packed_sha256 = ""
        for row in listing:
            name = str(row.get("name") or "")
            ident = row.get("id")
            # 必须是本次发布开始后才出现的新 ID；不能把原有同指纹旧文件
            # 当成“本次上传成功”。只接管本次网络歧义产生的新文件。
            if ident is None or str(ident) in getattr(self, "_batch_initial_ids", set()):
                continue
            if name.lower() == expected_name.lower() or name.startswith(stem + " ("):
                verdict = self._verify_remote_candidate(folder_id, row, packed_sha256)
                if verdict is False:
                    continue
                if verdict is None:
                    # 分享页尚未刷新/不可读时，用“内容指纹文件名 + 本批新 ID”
                    # 作为次级证明；两者同时满足才接管。
                    fingerprint = str((entry.get("sha256") or ""))[:8].lower()
                    if not fingerprint or fingerprint not in name.lower():
                        self._log(
                            f"云端候选无法验证内容且文件名不含指纹，拒绝接管：{name}",
                            "WARNING")
                        continue
                    self._log(
                        f"云端候选内容暂不可读，按新 ID + 内容指纹接管：{name}",
                        "WARNING")
                return {"id": ident, "name": name,
                        "size": expected_size, "packed_sha256": packed_sha256,
                        "adopted": True}
        return None

    def _verify_remote_candidate(self, folder_id: int, row: dict,
                                 expected_sha256: str) -> bool | None:
        """超时后接管前，实际下载候选并比对本次上传字节的 sha256。

        返回 True=一致、False=确定不一致、None=暂时无法验证（分享页未刷新等）。
        """
        if not expected_sha256:
            return None
        import tempfile
        from .provider_lanzou import LanzouShare
        temp_path = ""
        try:
            share_info = self.account.folder_share(folder_id)
            share = LanzouShare(str(share_info.get("url") or ""),
                                str(share_info.get("password") or ""))
            fd, temp_path = tempfile.mkstemp(prefix="pulses-adopt-", suffix=".zip")
            os.close(fd)
            share.download(str(row.get("file_id") or row.get("id")), temp_path,
                           raw_id=row.get("raw_id"))
            actual = hashing.sha256_file(temp_path, should_stop=self.cancel)
            return actual.lower() == expected_sha256.lower()
        except (OnlineError, OSError) as exc:
            self._log(f"云端候选内容暂时无法校验：{exc}", "WARNING")
            return None
        finally:
            if temp_path:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass

    def _upload_one(self, item: diff.DiffItem, folder_id: int, pack_dir: str,
                    base_done: int, total_bytes: int, on_progress) -> dict:
        entry = item.local or {}
        name = item.path
        cloud_name = self._cloud_name_for(entry, name)
        path = self._prepare_upload(entry, pack_dir, cloud_name)

        started = time.monotonic()

        def progress(done: int, _total: int) -> None:
            if on_progress is not None:
                elapsed = max(0.001, time.monotonic() - started)
                rate = format_size(int(done / elapsed)) + "/s"
                on_progress(base_done + min(done, item.size or done),
                            total_bytes, f"{name} · {rate}")

        try:
            size = os.path.getsize(path)
            self._log(f"准备上传 {item.path}（{format_size(size)}）", "INFO", verbose=True)
            # 必须以“真正要上传的字节”为准：计划生成后用户可能又改了文件，
            # 若继续沿用旧 sha，manifest 会指向旧内容而云端是新内容。
            digest = hashing.sha256_file(path, should_stop=self.cancel)
            expected = str(entry.get("sha256") or "").lower()
            if entry.get("type") == "folder":
                tree_now = hashing.tree_digest_zip(path)[0]
                if expected and tree_now.lower() != expected:
                    raise SourceError(
                        f"文件夹在检查后发生变化：{item.path}",
                        detail=f"计划 {expected[:12]} / 当前 {tree_now[:12]}",
                        hint="请重新检查并生成发布计划。")
                self._log(f"打包指纹 {digest[:12]}… 计算完成", "INFO", verbose=True)
            elif expected and digest.lower() != expected:
                raise SourceError(
                    f"文件在检查后发生变化：{item.path}",
                    detail=f"计划 {expected[:12]} / 当前 {digest[:12]}",
                    hint="请重新检查并生成发布计划。")
        except OSError as exc:
            raise SourceError(f"读取待上传文件失败：{item.path}",
                              detail=str(exc)) from exc
        self._log(f"开始上传 {cloud_name}", "INFO")
        info = self.account.upload(path, folder_id, progress=progress,
                                   cancel=self.cancel)
        returned = str(info.get("name") or cloud_name)
        self._log(f"上传完成 {returned}（{format_size(size)}）", "SUCCESS", verbose=True)
        return {"id": info.get("id"), "name": returned,
                "size": size, "packed_sha256": digest}

    def _prepare_upload(self, entry: dict, pack_dir: str,
                        cloud_name: str | None = None) -> str:
        """文件夹型先确定性打包，返回可上传的文件路径。

        cloud_name 是这次要用的云端文件名（带内容指纹），保证同名旧文件不会
        让玩家下错版本。
        """
        cloud_name = cloud_name or entry.get("path") or "upload.bin"
        if entry.get("type") == "folder":
            source = os.path.join(self.local_root,
                                  entry.get("target") or "")
            if not os.path.isdir(source):
                raise SourceError(f"找不到本地文件夹：{entry.get('target')}")
            archive = os.path.join(pack_dir, cloud_name)
            self._log(f"打包 {entry.get('target')} …", "PROCESS")
            packing.pack_folder(source, archive, should_stop=self.cancel)
            return archive
        source = os.path.join(self.local_root, entry.get("path") or "")
        if not os.path.isfile(source):
            raise SourceError(f"找不到本地文件：{entry.get('path')}")
        if not is_allowed_upload(cloud_name):
            raise SourceError(
                f"网盘不接受这个扩展名：{entry.get('path')}",
                hint="把这个文件放进一个 .zip 再发布。")
        target = os.path.join(pack_dir, cloud_name)
        if os.path.abspath(target) != os.path.abspath(source):
            shutil.copyfile(source, target)
            return target
        return source

    def _build_files(self, entries: list[dict], plan: diff.Plan,
                     packed: dict[str, int],
                     uploaded_names: dict[str, str],
                     deleted_paths: set[str] | None = None,
                     uploaded_meta: dict[str, dict] | None = None) -> list[dict]:
        """按“发布完成时云端真实有什么”拼 files 数组。

        - 本次上传成功的：用本地条目 + 网盘实际文件名（cloud）
        - 没上传/没勾选的：沿用旧 manifest 里的云端条目
        - 云端没有、这次也没上传的：不写进 manifest
        """
        local_by = {str(e.get("path", "")).lower(): e for e in entries}
        deleted_paths = deleted_paths or set()
        uploaded_meta = uploaded_meta or {}
        out: list[dict] = []
        for item in plan.items:
            key = item.path.lower()
            if key in deleted_paths:
                continue                      # 这次明确删掉的，不能再写进 manifest
            if key in uploaded_names:
                entry = dict(local_by.get(key) or item.local or {})
                entry = {k: v for k, v in entry.items() if not k.startswith("_")}
                cloud_name = uploaded_names[key]
                if cloud_name.lower() != str(entry.get("path", "")).lower():
                    entry["cloud"] = cloud_name
                if key in packed:
                    entry["packed_size"] = packed[key]
                uploaded = uploaded_meta.get(key) or {}
                if uploaded.get("packed_sha256"):
                    entry["packed_sha256"] = uploaded["packed_sha256"]
                out.append(entry)
            elif item.cloud:
                out.append({k: v for k, v in item.cloud.items()
                            if not k.startswith("_")})
            # local-only 且未上传 → 不在云端，manifest 里不能宣告它
        return out

    def _upload_manifest(self, manifest: dict, folder_id: int, pack_dir: str,
                         cloud_files: dict,
                         previous_manifest: dict | None = None,
                         cloud_list: list[dict] | None = None) -> dict:
        """先上传新清单，确认云端已有它，再清理旧清单。

        旧实现先删旧 .cfg 再上传；如果上传请求实际已成功但响应丢失，就会
        出现“新清单生效、调用方却以为失败并删掉新枪包”的事故。现在旧清单
        始终保留到新清单被列目录确认之后。
        """
        from .manifest import save
        target = os.path.join(pack_dir, MANIFEST_NAME)
        try:
            saved = save(manifest, target)
        except OSError as exc:
            raise SourceError("生成云端 manifest 失败",
                              detail=str(exc)) from exc
        size = os.path.getsize(target)
        old_ids = {str(row.get("id")) for row in list(cloud_files.values())
                   if row.get("id") is not None}
        old_ids |= {str(row.get("id")) for row in list(cloud_list or [])
                    if row.get("id") is not None}
        info = None
        try:
            info = self.account.upload(target, folder_id)
        except (OnlineError, OSError) as exc:
            # 请求可能已在服务端成功；先确认是否有“非旧 ID、大小一致”的清单。
            info = self._find_new_manifest(folder_id, size, old_ids)
            if info is None:
                self._log(
                    f"新 manifest 上传结果不确定，旧清单保持不动：{exc}",
                    "ERROR")
                if isinstance(exc, NetworkError):
                    raise ManifestUncertain(
                        "manifest 上传结果未确认：网络中断，可能已生效",
                        detail=str(exc)) from exc
                raise
            self._log(
                f"manifest 上传响应不确定，但云端已有新副本，已接管：{info['name']}",
                "WARNING")
        returned = str(info.get("name") or "")
        if not returned or not is_manifest_name(returned):
            raise SourceError(
                f"manifest 上传后被改名，云端可能残留不可识别文件：{returned}")
        info = dict(info)
        info["name"] = returned
        # 新清单已确认，才删除旧清单；只删 manifest，不碰枪包。
        for entry in list((cloud_files or {}).values()) + list(cloud_list or []):
            name = str(entry.get("name") or "")
            ident = entry.get("id")
            if not ident or not is_manifest_name(name):
                continue
            if str(ident) == str(info.get("id")):
                continue
            try:
                self.account.delete_file(ident)
                cloud_files.pop(name.lower(), None)
            except OnlineError as exc:
                self._log(f"清理旧 manifest 失败（不影响新清单）：{exc}", "WARNING")
        cloud_files[returned.lower()] = info
        self._log("云端 manifest 已更新", "SUCCESS")
        return saved

    def _find_new_manifest(self, folder_id: int, size: int,
                           old_ids: set[str]) -> dict | None:
        try:
            rows = self.account.list_files(folder_id)
        except OnlineError:
            return None
        for row in rows:
            name = str(row.get("name") or "")
            ident = row.get("id")
            if not ident or str(ident) in old_ids or not is_manifest_name(name):
                continue
            try:
                actual = int(row.get("size_bytes")
                             or _size_to_bytes(row.get("size")))
            except (TypeError, ValueError):
                actual = 0
            # 文件名本身已是强标识；列表体积只精确到 0.1K，不能当唯一条件。
            if actual == size or name.lower() == MANIFEST_NAME.lower() \
                    or name.lower().startswith(MANIFEST_NAME.lower() + "("):
                return {"id": ident, "name": name, "size": size}
        return None

    def _restore_manifest(self, previous: dict, folder_id: int, pack_dir: str,
                          cloud_files: dict) -> None:
        """发布失败时恢复旧 manifest（旧文件还在，玩家仍可下载旧版）。"""
        if not previous or not previous.get("files"):
            raise SourceError("云端没有可恢复的清单，请立即重新发布")
        try:
            from .manifest import save
            target = os.path.join(pack_dir, MANIFEST_NAME)
            save(previous, target)
            info = self.account.upload(target, folder_id)
            returned = str(info.get("name") or MANIFEST_NAME)
            if returned.lower() != MANIFEST_NAME.lower():
                raise SourceError("恢复清单被网盘改名，未能确认旧版本恢复")
            cloud_files[returned.lower()] = info
            self._log("已恢复旧 manifest", "WARNING")
        except Exception as exc:                    # noqa: BLE001
            self._log(f"恢复旧 manifest 失败：{exc}", "ERROR")
            raise SourceError("发布失败且旧清单恢复未确认，请检查云端目录",
                              detail=str(exc)) from exc
