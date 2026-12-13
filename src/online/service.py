"""
在线同步的门面（Service）。

把"解析网盘 / 比对 / 下载 / 安装 / 记账"串成两件事：

    check(ref)   检查更新 → Plan
    sync(ref, plan, selection) → SyncResult

界面层只跟这两个方法打交道，不需要知道蓝奏怎么解析、暂存怎么换。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import threading
import time
from dataclasses import dataclass, field

from . import (diff, hashing, manifest as manifest_mod, paths,
               repair as repair_mod, trash, updater)
from pulses import themes as themes_mod
from .downloader import Downloader
from .errors import (AuthError, CancelledError, ManifestError, NetworkError,
                     OnlineError, SourceError)
from .provider_lanzou import (LanzouShare, MANIFEST_NAME, format_size,
                              is_manifest_name)
from .provider_lanzou_account import LanzouAccount
from .publisher import PublishResult, Publisher

# 与主程序 PresetManager 的排除规则保持一致，否则「有改动」会误报
PROTECTED_FILES = {"tacz-pre.toml", ".export-state.json", "blacklist.txt"}
PROTECTED_DIRS = {"tacz_default_gun", "tacz-default-gun"}
META_FILES = {"index.json", "version.txt", "description.txt",
              "_pulses_manifest.cfg", "_pulses_manifest.txt"}

MANIFEST_LIMIT = 8 * 1024 * 1024


@dataclass
class PresetRef:
    """一个预设：名字、元数据目录、内容目录。

    预设"已应用"时，枪包被移到 TACZ 目录里，内容目录和元数据目录不是一个地方。
    """

    name: str
    path: str
    root: str
    applied: bool = False
    # 预设组部分加载时，枪包分散在 tacz 与父预设目录；检查/索引必须合并
    # 两个根目录，否则会把未选中的枪包误报成云端缺失。
    roots: tuple[str, ...] = ()

    @property
    def scan_roots(self) -> tuple[str, ...]:
        out: list[str] = []
        for item in (self.root, *self.roots):
            text = str(item or "")
            if text and text not in out:
                out.append(text)
        return tuple(out)


@dataclass
class SyncResult:
    preset: str = ""
    installed: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    bytes_downloaded: int = 0
    version: str = ""
    generation: int = 0
    cancelled: bool = False
    theme_installed: bool = False
    theme_removed: bool = False
    theme_error: str = ""

    @property
    def ok(self) -> bool:
        return not self.failed and not self.cancelled and not self.theme_error

    def summary(self) -> str:
        bits = []
        if self.installed:
            bits.append(f"安装 {len(self.installed)}")
        if self.removed:
            bits.append(f"删除 {len(self.removed)}")
        if self.failed:
            bits.append(f"失败 {len(self.failed)}")
        return " · ".join(bits) or "没有变化"


_OBFUSCATE_KEY = b"pulses-swap-online"


def _mask(text: str) -> str:
    """本地凭据的"打码"——只是别让明文躺在配置文件里，不是加密。"""
    raw = str(text or "").encode("utf-8")
    mixed = bytes(byte ^ _OBFUSCATE_KEY[i % len(_OBFUSCATE_KEY)]
                  for i, byte in enumerate(raw))
    return base64.b64encode(mixed).decode("ascii")


def _unmask(text: str) -> str:
    try:
        raw = base64.b64decode(str(text or "").encode("ascii"))
    except Exception:
        return ""
    mixed = bytes(byte ^ _OBFUSCATE_KEY[i % len(_OBFUSCATE_KEY)]
                  for i, byte in enumerate(raw))
    try:
        return mixed.decode("utf-8")
    except UnicodeDecodeError:
        return ""


def mask_account(name: str) -> str:
    """给界面看的账号：中间打码，够认人又不用把完整账号写在屏幕上。"""
    text = str(name or "").strip()
    if not text:
        return ""
    if "@" in text:
        user, _, domain = text.partition("@")
        keep = user[:2] if len(user) > 3 else user[:1]
        return f"{keep}***@{domain}"
    if text.isdigit() and len(text) >= 7:
        return f"{text[:3]}****{text[-4:]}"
    if len(text) <= 4:
        return text[0] + "***"
    return f"{text[:2]}***{text[-2:]}"


class AccountStore:
    """account.json：开发者认证信息（只在本机）。

    ``uid`` 是蓝奏的会话 ID（ylogin cookie），不是账号，别拿去登录或显示；
    ``username`` 才是登录用的手机号 / 邮箱。
    """

    VERSION = 1

    def __init__(self, path):
        self.path = str(path)
        self.data: dict = {}
        self.load()

    def load(self) -> None:
        if not os.path.isfile(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        if isinstance(data, dict) and data.get("version") == self.VERSION:
            self.data = data
            self._migrate()

    def _migrate(self) -> None:
        """旧版本把会话 ID 当成昵称存了下来 —— 那不是账号，清掉。"""
        uid = str(self.data.get("uid") or "")
        nickname = str(self.data.get("nickname") or "")
        if nickname and nickname == uid:
            self.data.pop("nickname", None)
        if not str(self.data.get("username") or "").strip():
            self.data.pop("username", None)
        if not str(self.data.get("nickname") or "").strip():
            self.data.pop("nickname", None)

    def save(self) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(self.path)) or ".",
                    exist_ok=True)
        temp = self.path + ".tmp"
        with open(temp, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, ensure_ascii=False, indent=1)
        os.replace(temp, self.path)

    @property
    def uid(self) -> str:
        return str(self.data.get("uid") or "")

    @property
    def username(self) -> str:
        """登录用的账号（手机号 / 邮箱）。旧版本没有这一项。"""
        return str(self.data.get("username") or "")

    @property
    def nickname(self) -> str:
        return str(self.data.get("nickname") or "")

    @property
    def label(self) -> str:
        """界面上显示的账号：有登录名就用打码后的登录名。"""
        for value in (self.username, self.nickname):
            if str(value or "").strip():
                return mask_account(value)
        return ""

    def password(self) -> str:
        return _unmask(self.data.get("secret") or "")

    def set(self, uid: str, password: str, nickname: str = "",
            username: str = "") -> None:
        self.data = {"version": self.VERSION, "uid": str(uid),
                     "username": str(username or ""),
                     "nickname": str(nickname or ""),
                     "secret": _mask(password)}
        self.save()

    def clear(self) -> None:
        self.data = {}
        try:
            os.unlink(self.path)
        except OSError:
            pass


class SourceStore:
    """sources.json 的读写。"""

    VERSION = 1

    def __init__(self, path):
        self.path = str(path)
        self.items: dict[str, dict] = {}
        self._lock = threading.RLock()
        self.load()

    def load(self) -> None:
        if not os.path.isfile(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            self.items = {}
            return
        if not isinstance(data, dict) or data.get("version") != self.VERSION:
            return
        sources = data.get("sources")
        if isinstance(sources, dict):
            self.items = {k: v for k, v in sources.items() if isinstance(v, dict)}

    def save(self) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(self.path)) or ".",
                    exist_ok=True)
        with self._lock:
            # 固定 `.tmp` 名会被两个同时读源的线程抢：一个 replace 后
            # 另一个的源文件已经不存在。用唯一临时文件，写入仍原子。
            temp = f"{self.path}.{os.getpid()}.{threading.get_ident()}.tmp"
            with open(temp, "w", encoding="utf-8") as fh:
                json.dump({"version": self.VERSION, "sources": self.items},
                          fh, ensure_ascii=False, indent=1, sort_keys=True)
            os.replace(temp, self.path)

    def get(self, name: str) -> dict:
        with self._lock:
            return dict(self.items.get(name) or {})

    def put(self, name: str, data: dict) -> None:
        with self._lock:
            self.items[name] = dict(data)
            self.save()

    def remove(self, name: str) -> None:
        with self._lock:
            if name in self.items:
                self.items.pop(name)
                self.save()

    def names(self) -> list[str]:
        return sorted(self.items)


class OnlineService:
    """在线同步门面。所有方法都是同步的，界面层放到工作线程里跑。"""

    def __init__(self, db_path, *, log=None, app_version: str = "",
                 sleep=None, account_base: str | None = None,
                 account_db: str | None = None):
        self.db_path = str(db_path)
        self.log = log
        self.app_version = app_version
        self.sleep = sleep
        self.account_base = account_base
        paths.ensure_dirs(self.db_path)
        self.sources = SourceStore(paths.sources_path(self.db_path))
        # 账号是「本机」级别的，不是「某个预设库」级别的：开发者可以先登录、
        # 再打开整合包，也可以在多个整合包之间来回切而不用反复登录。
        account_db = str(account_db or self.db_path)
        try:
            os.makedirs(os.path.join(account_db, paths.ONLINE_DIRNAME),
                        exist_ok=True)
        except OSError:
            pass
        self.accounts = AccountStore(
            os.path.join(account_db, paths.ONLINE_DIRNAME, "account.json"))
        self._account: LanzouAccount | None = None
        self._repair_plans: dict[str, dict] = {}

    # ------------------------------------------------------------------
    # 日志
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

    def _log_fields(self, event: str, level: str = "INFO", **fields) -> None:
        """一行式结构化日志：只带关键字段，列表最多展示 6 项。"""
        if not self.log:
            return

        def short(value):
            if isinstance(value, dict):
                bits = [f"{k}:{short(v)}" for k, v in list(value.items())[:6]]
                return "{" + ",".join(bits) + ("…}" if len(value) > 6 else "}")
            if isinstance(value, (list, tuple, set)):
                values = list(value)
                bits = [short(item) for item in values[:6]]
                return "[" + ",".join(bits) + ("…]" if len(values) > 6 else "]")
            text = str(value).replace("\n", " ").replace("\r", " ")
            return text[:120] + ("…" if len(text) > 120 else "")

        self._log(event + " " + " ".join(
            f"{key}={short(value)}" for key, value in fields.items()), level)

    # ------------------------------------------------------------------
    # 源配置
    # ------------------------------------------------------------------
    def source_of(self, preset: str) -> dict:
        return self.sources.get(preset)

    def bind(self, preset: str, url: str, password: str = "",
             *, cloud_path: str = "", auto_check: bool = True,
             fallback_url: str = "", fallback_password: str = "") -> dict:
        data = self.sources.get(preset)
        old_url = str((data.get("lanzou") or {}).get("url") or "")
        data.setdefault("lanzou", {})
        data["lanzou"]["url"] = str(url or "").strip()
        data["lanzou"]["password"] = str(password or "")
        fallback_url = str(fallback_url or "").strip()
        if fallback_url:
            data["lanzou"]["fallback"] = {"url": fallback_url,
                                          "password": str(fallback_password or "")}
        else:
            data["lanzou"].pop("fallback", None)
        data["lanzou"].pop("active_url", None)
        if cloud_path:
            data["cloud_path"] = str(cloud_path).strip()
        data["auto_check"] = bool(auto_check)
        self.sources.put(preset, data)
        # 换了源，旧源留下的云端 manifest 缓存就作废了 —— 拿旧缓存展示
        # “无法连接 · 用缓存”会让人以为新链接能用
        if old_url != data["lanzou"]["url"]:
            self._drop_cloud_cache(preset)
        self._log(f"预设「{preset}」已绑定源", "SUCCESS")
        return data

    def _drop_cloud_cache(self, preset: str) -> None:
        try:
            os.unlink(paths.cloud_manifest_path(self.db_path, preset))
        except OSError:
            pass

    def unbind(self, preset: str) -> None:
        self.sources.remove(preset)

    def is_bound(self, preset: str) -> bool:
        return bool((self.sources.get(preset).get("lanzou") or {}).get("url"))

    def _refresh_account_share(self, preset: str) -> None:
        """开发者已登录时，以账号里的 cloud_path 为准刷新分享链接。

        发布失败/网盘残留后，旧的 bind 分享链接可能指向另一个目录；
        继续读旧链接会表现成“云端没有发布内容”，但账号目录里其实有文件。
        """
        if not self._account:
            return
        record = self.sources.get(preset)
        cloud_path = str(record.get("cloud_path") or "").strip()
        if not cloud_path:
            return
        try:
            folder = self._account.find_path(cloud_path)
            if folder is None:
                return
            share = self._account.folder_share(folder)
            url = str(share.get("url") or "").strip()
            if not url:
                return
            old = str((record.get("lanzou") or {}).get("url") or "")
            if url != old:
                self._log_fields("cloud.share.refresh", preset=preset,
                                 old=old, new=url)
            record.setdefault("lanzou", {})
            record["lanzou"]["url"] = url
            record["lanzou"]["password"] = str(share.get("password") or "")
            record["share_url"] = url
            record["share_password"] = str(share.get("password") or "")
            record["folder_id"] = folder
            self.sources.put(preset, record)
        except Exception as exc:                     # noqa: BLE001
            self._log(f"刷新账号目录分享链接失败：{exc}", "WARNING")

    def _share_candidates(self, preset: str) -> list[LanzouShare]:
        """主链接 + 备用链接；上次成功的排最前（多源降级）。"""
        lanzou = self.sources.get(preset).get("lanzou") or {}
        active = str(lanzou.get("active_url") or "")
        pairs = [(str(lanzou.get("url") or "").strip(),
                  str(lanzou.get("password") or ""))]
        fallback = lanzou.get("fallback") or {}
        if isinstance(fallback, dict) and fallback.get("url"):
            pairs.append((str(fallback["url"]).strip(),
                          str(fallback.get("password") or "")))
        pairs = [(url, pwd) for url, pwd in pairs if url]
        if not pairs:
            raise SourceError("这个预设还没有绑定云端源",
                              hint="在预设的「来源」里填分享链接和密码。")
        pairs.sort(key=lambda item: 0 if item[0] == active else 1)
        return [LanzouShare(url, pwd, log=self.log, sleep=self.sleep)
                for url, pwd in pairs]

    def _make_share(self, preset: str) -> LanzouShare:
        return self._share_candidates(preset)[0]

    def _mark_active(self, preset: str, url: str) -> None:
        record = self.sources.get(preset)
        lanzou = record.setdefault("lanzou", {})
        if str(lanzou.get("active_url") or "") != url:
            lanzou["active_url"] = url
            self.sources.put(preset, record)

    def test_source(self, url: str, password: str = "") -> dict:
        """测试连接：不写任何状态，只回报能不能用。"""
        share = LanzouShare(url, password, log=self.log, sleep=self.sleep)
        info = share.probe()
        info["manifest_ok"] = False
        if info["has_manifest"]:
            try:
                self._fetch_manifest(share)
                info["manifest_ok"] = True
            except OnlineError as exc:
                info["manifest_error"] = str(exc)
        return info

    # ------------------------------------------------------------------
    # manifest 缓存
    # ------------------------------------------------------------------
    def _fetch_manifest(self, share: LanzouShare) -> dict:
        candidates = (share.find_manifests()
                      if hasattr(share, "find_manifests")
                      else [share.find_manifest()])
        candidates = [item for item in candidates if item]
        if not candidates:
            raise SourceError(
                "云端还没有发布内容",
                hint="让发布者先发布一次；或检查分享链接是不是这个预设的。")
        valid: list[tuple[int, int, int, dict, str, int]] = []
        errors: list[str] = []
        self._log_fields("cloud.manifest.candidates", count=len(candidates),
                         names=[str(item.get("name") or "?") for item in candidates])
        for index, found in enumerate(candidates):
            try:
                raw = share.fetch_bytes(found["file_id"],
                                        raw_id=found.get("raw_id"),
                                        limit=MANIFEST_LIMIT)
                text = raw.decode("utf-8-sig")
                data = manifest_mod.loads(
                    text, fmt="cfg" if str(found.get("name") or "").lower().endswith(".cfg")
                    else "")
                valid.append((int(data.get("generation") or 0),
                              len(data.get("files") or []), -index, data,
                              str(found.get("name") or ""), len(raw)))
            except UnicodeDecodeError as exc:
                errors.append(f"{found.get('name')}: 不是 UTF-8 文本（{exc}）")
            except ManifestError as exc:
                errors.append(f"{found.get('name')}: {exc}")
            except Exception as exc:                # noqa: BLE001
                errors.append(f"{found.get('name')}: {exc}")
        if not valid:
            self._log("云端 manifest 全部读取失败：" + "；".join(errors[:5]),
                      "ERROR")
            raise ManifestError(
                "云端 manifest 损坏，无法读取",
                detail="；".join(errors[:3]) or "没有可用的 manifest",
                hint="如果确认云端枪包没被改动，可以用“修复云端清单”只重建清单。")
        valid.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
        chosen = valid[0]
        self._log_fields("cloud.manifest.selected", file=chosen[4],
                         bytes=chosen[5], schema=chosen[3].get("schema"),
                         version=chosen[3].get("version"),
                         generation=chosen[0], files=chosen[1],
                         sha256=(chosen[3].get("manifest_sha256") or "-")[:16])
        if len(candidates) > 1:
            self._log_fields("cloud.manifest.multiple", "WARNING",
                             count=len(candidates), chosen=chosen[4],
                             generation=chosen[0], files=chosen[1])
        # 把 manifest 声明的云端文件与分享页实际文件对一遍，专门暴露
        # “清单有、文件没有”或“文件有、清单空”的现场。
        try:
            actual = [item for item in share.list_files()
                      if not is_manifest_name(item.get("name"))]
            actual_names = {str(item.get("name") or "").lower()
                            for item in actual}
            declared = {str(entry.get("cloud") or entry.get("path") or "").lower()
                        for entry in (chosen[3].get("files") or [])}
            missing = sorted(declared - actual_names)
            if not declared and actual:
                self._log_fields("cloud.files", "ERROR", actual=len(actual),
                                 manifest_refs=0,
                                 sample=[str(item.get("name") or "")
                                         for item in actual[:6]])
            elif missing:
                self._log_fields("cloud.files", "ERROR", actual=len(actual),
                                 manifest_refs=len(declared),
                                 missing=missing[:8])
            else:
                self._log_fields("cloud.files", actual=len(actual),
                                 manifest_refs=len(declared))
        except Exception as exc:                    # noqa: BLE001
            self._log(f"云端文件核对失败：{exc}", "WARNING")
        return chosen[3]

    def _fetch_manifest_bounded(self, share: LanzouShare,
                                timeout: float = 25.0) -> dict:
        """读分享里的 manifest，最多等 timeout 秒。

        网盘抽风时「解析分享页 → 轮询直链」这条重试链能卡好几分钟，
        界面上就是「一直在检查、连不上」。到点明确失败，调用方不得退回缓存。
        """
        box: dict = {}

        def work():
            try:
                box["data"] = self._fetch_manifest(share)
            except OnlineError as exc:
                box["error"] = exc
            except Exception as exc:                    # noqa: BLE001
                box["error"] = exc

        worker = threading.Thread(target=work, daemon=True,
                                  name="manifest-read")
        worker.start()
        worker.join(max(3.0, float(timeout)))
        if worker.is_alive():
            raise NetworkError(f"读取云端内容超过 {int(timeout)} 秒",
                               hint="网络不太顺，稍后再试。", retryable=True)
        if "data" in box:
            return box["data"]
        error = box.get("error")
        if isinstance(error, OnlineError):
            raise error
        if error is not None:
            raise NetworkError(f"读取云端内容失败：{error}")
        raise NetworkError("读取云端内容失败")

    def _save_cloud_manifest(self, preset: str, data: dict) -> None:
        try:
            manifest_mod.save(data, paths.cloud_manifest_path(self.db_path, preset))
        except OSError as exc:
            self._log(f"保存云端 manifest 失败: {exc}", "WARNING")

    def load_cloud_manifest(self, preset: str) -> dict | None:
        path = paths.cloud_manifest_path(self.db_path, preset)
        if not os.path.isfile(path):
            return None
        try:
            return manifest_mod.load(path)
        except (ManifestError, OSError):
            return None

    def save_local_manifest(self, preset: str, entries: list[dict]) -> bool:
        path = paths.local_manifest_path(self.db_path, preset)
        data = {"schema": manifest_mod.SCHEMA, "name": preset,
                "files": entries}
        try:
            manifest_mod.save(data, path)
            return True
        except (ManifestError, OSError):
            return False

    def load_local_manifest(self, preset: str) -> list[dict]:
        path = paths.local_manifest_path(self.db_path, preset)
        if not os.path.isfile(path):
            return []
        try:
            return manifest_mod.load(path).get("files", [])
        except (ManifestError, OSError):
            return []

    def _touch_source(self, preset: str, data: dict) -> None:
        record = self.sources.get(preset)
        # 看见云端版本不代表已安装/发布该版本，二者必须分开记录。
        record["checked_version"] = str(data.get("version") or "")
        record["checked_generation"] = int(data.get("generation") or 0)
        record["last_check"] = int(time.time())
        self.sources.put(preset, record)

    def _sanitize_cloud(self, cloud: dict) -> dict:
        """丢掉 manifest 里那些"永远不会出现在本地"的元数据条目。

        扫描时被排除的文件（index.json / description.txt / .DS_Store …）如果
        出现在 manifest 里，会变成"云端有、本地没有"→ 每次检查都提示更新，
        用户点同步又装不进去，死循环。这里直接过滤掉。
        """
        files = cloud.get("files") or []
        kept, dropped = [], []
        for entry in files:
            head = str(entry.get("path") or "").split("/")[0]
            if hashing.is_metadata_name(head):
                dropped.append(entry.get("path"))
            else:
                kept.append(entry)
        if dropped:
            self._log(f"manifest 含 {len(dropped)} 个元数据文件，已忽略："
                      f"{dropped[:3]}", "WARNING")
            cloud = dict(cloud)
            cloud["files"] = kept
        return cloud

    # ------------------------------------------------------------------
    # 主题包索引
    # ------------------------------------------------------------------
    def _local_theme(self, ref: PresetRef, local_entries: list[dict] | None = None):
        file_path = os.path.join(ref.path, themes_mod.FILENAME)
        if not os.path.isfile(file_path):
            return None
        entries = local_entries
        if entries is None:
            entries = self.scan(ref)
        return themes_mod.load(file_path, preset=ref.name,
                               gunpacks={str(e.get("path") or ""): e
                                         for e in entries})

    def _fetch_theme_index(self, share: LanzouShare,
                           manifest: dict) -> tuple[dict, bytes] | None:
        ref = manifest.get("theme_index")
        if not ref:
            return None
        target = str(ref.get("path") or "")
        files = share.list_files()
        match = next((item for item in files
                      if str(item.get("name") or "").lower() == target.lower()),
                     None)
        if match is None:
            raise SourceError(
                f"云端缺少主题包索引：{target}",
                hint="请发布者重新上传；旧版本枪包仍可正常使用。")
        raw = share.fetch_bytes(match["file_id"],
                                raw_id=match.get("raw_id"),
                                limit=8 * 1024 * 1024)
        digest = hashlib.sha256(raw).hexdigest()
        expected = str(ref.get("sha256") or "").lower()
        if expected and digest != expected:
            raise SourceError("主题包索引校验失败，内容可能被改动过",
                              hint="已停止安装主题包；请联系发布者。")
        if ref.get("size") and len(raw) != int(ref["size"]):
            raise SourceError("主题包索引大小与云端清单不一致")
        gunpacks = {str(entry.get("path") or ""): entry
                    for entry in manifest.get("files") or []}
        data = themes_mod.load_bytes(raw,
                                     preset=str(manifest.get("name") or ""),
                                     gunpacks=gunpacks)
        return data, raw

    def _set_plan_theme(self, plan: diff.Plan, cloud: dict,
                        local_theme: dict | None, cloud_theme: dict | None,
                        error: str = "", cloud_raw: bytes = b"") -> None:
        cloud_ref = cloud.get("theme_index") or {}
        # manifest 引用的是实际 JSON 文件字节摘要，不是内部规范化摘要；
        # 两种摘要混用会让相同主题每次都被判成有更新。
        local_sha = (themes_mod.file_sha256(local_theme)
                     if local_theme else "")
        cloud_sha = str(cloud_ref.get("sha256") or "")
        plan.theme_local_sha = local_sha
        plan.theme_cloud_sha = cloud_sha
        plan.theme_cloud = cloud_theme
        plan.theme_cloud_raw = cloud_raw
        plan.theme_revision = int((cloud_theme or cloud_ref).get("revision") or 0)
        plan.theme_names = [str(item.get("name") or "")
                            for item in (cloud_theme or {}).get("themes") or []]
        plan.theme_changed = bool(cloud_theme) and local_sha != cloud_sha
        plan.theme_removed = bool(local_theme) and not bool(cloud_ref)
        plan.theme_error = str(error or "")

    # ------------------------------------------------------------------
    # 扫描
    # ------------------------------------------------------------------
    def scan(self, ref: PresetRef, *, should_stop=None) -> list[dict]:
        """扫描本地预设，并保证本地 manifest 落盘。

        旧版预设可能只有枪包、没有 ``.online/local/<preset>.json``；
        这里现场算一遍并保存，后续启动/离线展示可以直接读缓存。

        预设组部分加载时 ``ref.scan_roots`` 同时包含 tacz 与父预设目录，
        合并后才是完整父预设。
        """
        manifest_path = paths.local_manifest_path(self.db_path, ref.name)
        existed = os.path.isfile(manifest_path)
        self._log_fields("local.manifest.check", path=manifest_path,
                         exists=existed)
        entries: list[dict] = []
        seen: dict[str, int] = {}
        for root in ref.scan_roots:
            cache = hashing.HashCache(paths.cache_path(self.db_path, root),
                                      root=root)
            part = hashing.scan_local(root, cache, should_stop=should_stop)
            for entry in part:
                key = str(entry.get("path") or "").lower()
                if key in seen:
                    self._log(
                        f"扫描根目录重叠：{key} 同时出现在 {root}，已保留先扫描项",
                        "WARNING")
                    continue
                seen[key] = len(entries)
                entries.append(entry)
        saved = self.save_local_manifest(ref.name, entries)
        self._log_fields("local.manifest.write",
                         "INFO" if saved else "ERROR",
                         path=manifest_path, existed=existed,
                         entries=len(entries), saved=saved)
        if not existed:
            self._log_fields("local.manifest.rebuilt", preset=ref.name,
                             entries=len(entries))
        return entries

    def inspect_share(self, url: str, password: str = "") -> dict:
        """只读地看一眼分享里有什么（用于"从云端添加预设"）。"""
        share = LanzouShare(url, password, log=self.log, sleep=self.sleep)
        manifest = self._fetch_manifest(share)
        total = sum(int(entry.get("packed_size") or entry.get("size") or 0)
                    for entry in manifest.get("files") or [])
        return {"name": str(manifest.get("name") or ""),
                "version": str(manifest.get("version") or ""),
                "files": len(manifest.get("files") or []),
                "total_bytes": total,
                "notes": str(manifest.get("notes") or ""),
                "manifest": manifest}

    # ------------------------------------------------------------------
    # 检查更新
    # ------------------------------------------------------------------
    def check(self, ref: PresetRef, *, role: str = "player",
              allow_cache: bool = True, prefer_cache: bool = False,
              cache_ttl: int = 900,
              max_file_size: int = diff.DEFAULT_MAX_FILE,
              on_phase=None) -> diff.Plan:
        def phase(text: str) -> None:
            if on_phase is not None:
                try:
                    on_phase(text)
                except Exception:                       # noqa: BLE001
                    pass

        cloud = None
        offline = False
        source_error = ""
        last_error: OnlineError | None = None
        phase("连接云端…")
        self._log_fields("check.start", preset=ref.name, local_root=ref.root,
                         local_manifest=paths.local_manifest_path(
                             self.db_path, ref.name),
                         role=role)
        # 保留旧参数供调用方兼容，但任何云端检查都必须实时读取。
        # 本地哈希缓存仍可复用；历史云端 manifest 不能证明当前远端内容。
        # 开发者有账号时，先用账号里的 cloud_path 校准分享链接；
        # 旧 bind 链接可能指向旧目录，会误报“云端没有发布内容”。
        self._refresh_account_share(ref.name)
        # 主链接 + 备用链接一共只给 45 秒：别在一个源上吊死
        deadline = time.monotonic() + 45.0
        for share in self._share_candidates(ref.name):
            remaining = deadline - time.monotonic()
            if remaining < 4:
                break
            try:
                self._log(f"读取云端源：{share.share_url}", "INFO", verbose=True)
                cloud = self._fetch_manifest_bounded(
                    share, timeout=min(25.0, remaining))
                self._log_fields("cloud.manifest.downloaded",
                                 source=share.share_url,
                                 version=cloud.get("version") or "-",
                                 generation=cloud.get("generation") or 0,
                                 files=len(cloud.get("files") or []),
                                 sha256=(cloud.get("manifest_sha256") or "-")[:16])
                self._mark_active(ref.name, share.share_url)
                self._save_cloud_manifest(ref.name, cloud)
                self._touch_source(ref.name, cloud)
                break
            except OnlineError as exc:
                last_error = exc
                self._log(f"源不可用（{share.share_url}）：{exc}", "WARNING")
        if cloud is None:
            source_error = str(last_error or "没有可用的源")
            raise last_error or SourceError(source_error)

        cloud = self._sanitize_cloud(cloud)
        if role == "player":
            missing = [str(e.get("path") or "") for e in cloud.get("files", [])
                       if not str(e.get("sha256") or "").strip()]
            if missing:
                raise SourceError(
                    "云端清单是旧版格式，缺少文件校验值，无法安全安装",
                    detail=", ".join(missing[:5]),
                    hint="请发布者用新版重新发布后再同步；不要跳过校验。")
        phase("扫描本地文件…")
        local = self.scan(ref)
        local_paths = {str(e.get("path") or "").lower() for e in local}
        cloud_paths = {str(e.get("path") or "").lower()
                       for e in (cloud.get("files") or [])}
        if cloud_paths - local_paths:
            self._log_fields("compare.cloud_only_paths", "WARNING",
                             count=len(cloud_paths - local_paths),
                             sample=sorted(cloud_paths - local_paths)[:6])
        if local_paths - cloud_paths:
            self._log_fields("compare.local_only_paths", "WARNING",
                             count=len(local_paths - cloud_paths),
                             sample=sorted(local_paths - cloud_paths)[:6])
        self._log_fields("compare.entries", cloud=len(cloud_paths),
                         local=len(local_paths),
                         cloud_sample=[str(e.get("path") or "")
                                       for e in (cloud.get("files") or [])[:4]],
                         local_sample=[str(e.get("path") or "")
                                       for e in local[:4]])
        plan = diff.compare(local, cloud, role=role,
                            app_version=self.app_version,
                            max_file_size=max_file_size)
        cloud_theme = None
        cloud_theme_error = ""
        local_theme_error = ""
        cloud_theme_raw = b""
        try:
            fetched = self._fetch_theme_index(share, cloud)
            if fetched is not None:
                cloud_theme, cloud_theme_raw = fetched
        except Exception as exc:                    # noqa: BLE001
            cloud_theme_error = str(exc)
            self._log(f"主题包索引读取失败：{exc}", "ERROR")
        local_theme = None
        try:
            local_theme = self._local_theme(ref, local)
        except Exception as exc:                    # noqa: BLE001
            local_theme_error = str(exc)
            self._log(f"本地主题包索引不可用：{exc}", "WARNING")
        theme_error = cloud_theme_error
        self._set_plan_theme(plan, cloud, local_theme, cloud_theme, theme_error,
                             cloud_raw=cloud_theme_raw)
        plan.theme_local_error = local_theme_error
        if local_theme_error and not (cloud.get("theme_index") or {}):
            # 本地索引坏了、云端是普通预设：同步时应移除坏索引。
            plan.theme_removed = True
        self._log_fields("theme.compare", preset=ref.name,
                         local=bool(local_theme), cloud=bool(cloud_theme),
                         changed=plan.theme_changed, removed=plan.theme_removed,
                         error=theme_error[:120] if theme_error else "-",
                         themes=len(plan.theme_names))
        if cloud_theme_error and role == "player":
            plan.blocked.append(f"主题包索引不可用：{cloud_theme_error}")
        counts = plan.counts()
        if not local:
            self._log(f"本地扫描到 0 项：{ref.root}（检查预设是否已应用，文件可能还在 tacz）",
                      "ERROR")
        if not (cloud.get("files") or []):
            self._log("云端 manifest 的 files 数组为空：云端可能只有空清单，"
                      "或读取到了旧的空清单", "ERROR")
        self._log_fields("compare.done", local=len(local),
                         cloud=len(cloud.get("files") or []),
                         counts=counts, summary=plan.summary())
        for action, label in ((diff.DOWNLOAD, "待下载"),
                              (diff.UPLOAD, "待上传"),
                              (diff.ASK_DELETE_LOCAL, "本地多余"),
                              (diff.DELETE_CLOUD, "云端多余"),
                              (diff.SKIP, "一致")):
            items = [i.path for i in plan.items if i.action == action]
            if items:
                self._log(f"比对明细 · {label} {len(items)}："
                          + ", ".join(items[:8])
                          + (" …" if len(items) > 8 else ""), "INFO")
        if counts.get(diff.ASK_DELETE_LOCAL) or counts.get(diff.DELETE_CLOUD):
            local_only = [i.path for i in plan.items
                          if i.action == diff.ASK_DELETE_LOCAL]
            cloud_only = [i.path for i in plan.items
                          if i.action == diff.DELETE_CLOUD]
            if local_only:
                self._log("仅本地存在（云端清单未包含）："
                          + ", ".join(local_only[:8]), "WARNING")
            if cloud_only:
                self._log("仅云端存在（本地清单未包含）："
                          + ", ".join(cloud_only[:8]), "WARNING")
        plan.offline = offline
        plan.source_error = source_error
        plan._cloud_snapshot = json.dumps(cloud, sort_keys=True, ensure_ascii=False)
        plan._local_snapshot = json.dumps(local, sort_keys=True, ensure_ascii=False)
        self._log_fields("publish.plan", preset=ref.name,
                         local=len(local), cloud=len(cloud.get("files") or []),
                         counts=plan.counts(), summary=plan.summary(),
                         cloud_version=plan.cloud_version,
                         cloud_generation=plan.cloud_generation)
        return plan

    # ------------------------------------------------------------------
    # 同步
    # ------------------------------------------------------------------
    def sync(self, ref: PresetRef, plan: diff.Plan, selection,
             *, on_item=None, on_progress=None, cancel=None) -> SyncResult:
        if plan.offline:
            raise SourceError("不能执行离线缓存同步计划，请重新联网检查")
        if plan.blocked:
            raise SourceError("当前版本无法同步这个预设：" + "；".join(plan.blocked))
        if getattr(plan, "_cloud_snapshot", None) is not None:
            fresh = self.check(ref, role="player", allow_cache=False, prefer_cache=False)
            if (fresh.blocked or fresh.theme_error
                    or fresh._cloud_snapshot != plan._cloud_snapshot
                    or fresh._local_snapshot != plan._local_snapshot
                    or fresh.theme_local_sha != plan.theme_local_sha
                    or fresh.theme_cloud_sha != plan.theme_cloud_sha
                    or fresh.theme_changed != plan.theme_changed
                    or fresh.theme_removed != plan.theme_removed):
                raise SourceError("本地、云端或主题包配置在检查后发生变化，请重新检查再同步")
        items = plan.selected_items(selection)
        theme_only = bool(plan.theme_changed or plan.theme_removed)
        if not items and not theme_only:
            raise SourceError("没有可执行的同步项，请重新检查并选择文件")
        # 主题索引是独立于枪包的同步项。枪包无差异时也必须安装/移除索引，
        # 并推进对应云端版本；不能要求用户额外改一个枪包才能收到配置。
        downloads = [i for i in items if i.action in (diff.DOWNLOAD, diff.REPAIR)]
        removals = [i for i in items
                    if i.action in (diff.DELETE_LOCAL, diff.ASK_DELETE_LOCAL)]
        result = SyncResult(preset=ref.name,
                            version=plan.cloud_version,
                            generation=plan.cloud_generation)
        self._log_fields("sync.start", preset=ref.name,
                         cloud_version=plan.cloud_version,
                         generation=plan.cloud_generation,
                         downloads=len(downloads), removals=len(removals),
                         theme_changed=plan.theme_changed,
                         theme_removed=plan.theme_removed,
                         counts=plan.counts())

        staging = paths.staging_dir(self.db_path, ref.name)
        shutil.rmtree(staging, ignore_errors=True)
        os.makedirs(staging, exist_ok=True)
        installer = updater.Installer(ref.root, str(staging), log=self.log)

        try:
            if downloads:
                share = self._make_share(ref.name)
                downloader = Downloader(share, str(staging), log=self.log,
                                        cancel=cancel)
                results = downloader.run(
                    [i.cloud for i in downloads],
                    on_item=on_item, on_progress=on_progress)
                for item, outcome in zip(downloads, results):
                    if cancel is not None and cancel():
                        raise CancelledError("同步已取消")
                    if not outcome.ok:
                        result.failed.append((item.path, outcome.error))
                        continue
                    try:
                        installer.install(outcome.entry, outcome.staged)
                        result.installed.append(item.path)
                        result.bytes_downloaded += outcome.bytes
                    except (OSError, OnlineError) as exc:
                        result.failed.append((item.path, str(exc)))
                        self._log(f"安装失败 {item.path}: {exc}", "ERROR")

            for item in removals:
                if cancel is not None and cancel():
                    raise CancelledError("同步已取消")
                entry = item.local or {}
                if installer.remove_local(entry):
                    result.removed.append(item.path)
                else:
                    result.failed.append((item.path, "本地文件移入回收站失败"))

            if cancel is not None and cancel():
                raise CancelledError("同步已取消")
            if not result.failed and not result.cancelled:
                self._install_theme(ref, plan, result)
            # 取消时只装好了一部分：不能把版本/manifest 推进到云端。
            self._finish(ref, plan, result,
                         all_ok=not result.failed and not result.cancelled)
            self._log_fields("sync.result", preset=ref.name, ok=result.ok,
                             installed=len(result.installed),
                             removed=len(result.removed),
                             failed=len(result.failed),
                             bytes=result.bytes_downloaded)
            return result
        except CancelledError:
            # 取消不是失败：把已经装好的部分如实报出去，让界面能显示进度
            result.cancelled = True
            self._log_fields("sync.result", preset=ref.name, ok=False,
                             cancelled=True, installed=len(result.installed),
                             failed=len(result.failed))
            return result
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def _install_theme(self, ref: PresetRef, plan: diff.Plan,
                       result: SyncResult) -> None:
        """枪包全部装好后再落主题索引；任一主题引用缺失就拒绝安装。"""
        if plan.theme_error:
            result.theme_error = plan.theme_error
            self._log(f"主题包索引未安装：{plan.theme_error}", "WARNING")
            return
        if plan.theme_removed:
            target = os.path.join(ref.path, themes_mod.FILENAME)
            if os.path.isfile(target):
                try:
                    themes_mod.backup(target)
                    os.unlink(target)
                    result.theme_removed = True
                    self._log("云端已改回普通预设，本地主题索引已移除（保留备份）",
                              "INFO")
                except OSError as exc:
                    result.theme_error = str(exc)
                    self._log(f"移除本地主题索引失败：{exc}", "WARNING")
            return
        if not plan.theme_changed or not plan.theme_cloud:
            return
        refs = themes_mod.union_gunpacks(plan.theme_cloud, None)
        actual = {str(name).lower()
                  for name in self.fingerprints_of_roots(ref).keys()}
        missing = [name for name in refs if str(name).lower() not in actual]
        if missing:
            result.theme_error = (
                f"主题包引用了 {len(missing)} 个未安装的枪包：{missing[:3]}")
            self._log(result.theme_error, "ERROR")
            return
        target = os.path.join(ref.path, themes_mod.FILENAME)
        try:
            os.makedirs(ref.path, exist_ok=True)
            temp = target + ".tmp"
            raw = getattr(plan, "theme_cloud_raw", b"")
            with open(temp, "wb") as handle:
                handle.write(raw or themes_mod.dump_bytes(plan.theme_cloud))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, target)
            result.theme_installed = True
            self._log(
                f"主题包索引已更新：{len(plan.theme_cloud.get('themes') or [])} 个主题",
                "SUCCESS")
        except OSError as exc:
            result.theme_error = str(exc)
            self._log(f"安装主题包索引失败：{exc}", "ERROR")

    def _finish(self, ref: PresetRef, plan: diff.Plan,
                result: SyncResult, *, all_ok: bool) -> None:
        """同步成功后更新 index.json / version.txt / 本地 manifest。"""
        cloud = self.load_cloud_manifest(ref.name) or {}
        # 部分勾选仅代表这些条目执行成功，不能把整个预设版本提前推进。
        actual = self.scan(ref)
        remaining = diff.compare(actual, self._sanitize_cloud(cloud), role="player",
                                 app_version=self.app_version)
        incomplete = any(i.action in (diff.DOWNLOAD, diff.REPAIR, diff.BLOCKED)
                         for i in remaining.items)
        all_ok = all_ok and not incomplete and not result.theme_error

        try:
            # 有文件失败时不能把版本推进到云端新版本：本地并不完整
            self.update_index(ref, version=plan.cloud_version if all_ok else "")
        except OSError as exc:
            self._log(f"更新 index.json 失败: {exc}", "WARNING")

        record = self.sources.get(ref.name)
        record["last_sync"] = int(time.time())
        if all_ok:
            record["last_version"] = (plan.cloud_version
                                      or record.get("last_version", ""))
            record["last_generation"] = plan.cloud_generation
        self.sources.put(ref.name, record)

    # ------------------------------------------------------------------
    # index.json / version.txt
    # ------------------------------------------------------------------
    def fingerprints_of_roots(self, ref: PresetRef) -> dict:
        merged: dict[str, dict] = {}
        for root in ref.scan_roots:
            merged.update(self.fingerprints_of(root))
        return merged

    def fingerprints_of(self, root: str) -> dict:
        """按主程序的口径，列出 root 下的枪包指纹。"""
        out: dict[str, dict] = {}
        if not os.path.isdir(root):
            return out
        try:
            names = sorted(os.listdir(root))
        except OSError:
            return out
        for name in names:
            if name in META_FILES or name in PROTECTED_FILES \
                    or name in PROTECTED_DIRS or name.startswith(".") \
                    or hashing.is_metadata_name(name):
                continue
            fingerprint = hashing.item_fingerprint(os.path.join(root, name))
            if fingerprint:
                out[name] = fingerprint
        return out

    def update_index(self, ref: PresetRef, *, version: str = "") -> dict:
        """把 index.json 与 version.txt 对齐到当前内容。"""
        index_file = os.path.join(ref.path, "index.json")
        data: dict = {}
        if os.path.isfile(index_file):
            try:
                with open(index_file, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
            except (OSError, ValueError):
                data = {}
        data["name"] = ref.name
        if version:
            data["version"] = version
        data.setdefault("version", "v1.0.0")
        data["gunpacks"] = self.fingerprints_of_roots(ref)
        data["applied"] = bool(data.get("applied", ref.applied))
        data.setdefault("incremental_count", 0)
        os.makedirs(ref.path, exist_ok=True)
        with open(index_file, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
        try:
            with open(os.path.join(ref.path, "version.txt"), "w",
                      encoding="utf-8") as fh:
                fh.write(str(data.get("version") or ""))
        except OSError:
            pass
        return data

    # ------------------------------------------------------------------
    # 诊断
    # ------------------------------------------------------------------
    def diagnose(self, ref: PresetRef, *, role: str = "player",
                 deep: bool = True) -> dict:
        """自检：把"能不能同步"拆成一条条能看懂的结果。

        deep=False 只查本地（不碰网络），deep=True 会真的去读一次云端 manifest。
        """
        checks: list[dict] = []

        def add(name: str, ok: bool, detail: str = "") -> None:
            checks.append({"name": name, "ok": bool(ok),
                           "detail": str(detail or "")})

        # ① 状态目录
        try:
            paths.ensure_dirs(self.db_path)
            probe = os.path.join(self.db_path, paths.ONLINE_DIRNAME,
                                 ".write_probe")
            with open(probe, "w", encoding="utf-8") as fh:
                fh.write("ok")
            os.unlink(probe)
            add("状态目录可写", True, str(paths.online_dir(self.db_path)))
        except OSError as exc:
            add("状态目录可写", False, exc)

        # ② 本地内容目录
        try:
            root = os.path.abspath(ref.root)
            exists = os.path.isdir(root)
            add("预设目录存在", exists, root)
            if exists:
                free = self._free_space(root)
                add("磁盘剩余空间", free > 64 * 1024 * 1024,
                    f"{free / 1048576:.0f} MB")
        except OSError as exc:
            add("预设目录存在", False, exc)

        # ③ 源配置
        source = self.sources.get(ref.name)
        lanzou = source.get("lanzou") or {}
        if role == "developer":
            cloud_path = str(source.get("cloud_path") or "")
            add("已填云端路径", bool(cloud_path), cloud_path or "未填")
            add("账号已认证", self.has_account(),
                self.accounts.uid or "未登录")
        else:
            url = str(lanzou.get("url") or "")
            add("已绑定分享链接", bool(url), url or "未绑定")
            if url:
                add("分享密码", True,
                    "已填写" if lanzou.get("password") else "未填（公开分享）")

        # ④ 云端可达性（可选）
        if deep:
            if role == "developer":
                try:
                    account = self._require_account()
                    folder = self._folder_of(ref.name, account)
                    add("云端目录可用", True, f"folder #{folder}")
                except OnlineError as exc:
                    add("云端目录可用", False, exc)
            elif lanzou.get("url"):
                try:
                    share = LanzouShare(lanzou.get("url"), lanzou.get("password") or "",
                                        log=self.log, sleep=self.sleep)
                    listing = share.list_files(refresh=True)
                    add("分享链接可访问", True, f"{len(listing)} 个文件")
                    try:
                        cloud = self._fetch_manifest(share)
                        add("云端 manifest 可读", True,
                            f"v{cloud.get('version') or '?'} · "
                            f"generation {cloud.get('generation')}")
                        min_app = str(cloud.get("min_app") or "")
                        if min_app and self.app_version:
                            from .manifest import is_newer
                            add("程序版本满足要求",
                                not is_newer(min_app, self.app_version),
                                f"需要 {min_app}，当前 {self.app_version}")
                    except OnlineError as exc:
                        add("云端 manifest 可读", False, exc)
                except OnlineError as exc:
                    add("分享链接可访问", False, exc)

        return {"preset": ref.name, "role": role,
                "ok": all(item["ok"] for item in checks),
                "checks": checks}

    @staticmethod
    def _free_space(path: str) -> int:
        try:
            import shutil as _shutil
            return _shutil.disk_usage(path).free
        except OSError:
            return 0

    # ------------------------------------------------------------------
    # 启动维护
    # ------------------------------------------------------------------
    def recover_all(self) -> list[str]:
        """处理上次中断的安装（程序被强杀时留下的半成品）。"""
        notes: list[str] = []
        root_dir = paths.staging_root(self.db_path)
        if not root_dir.is_dir():
            return notes
        for child in sorted(root_dir.iterdir()):
            if not child.is_dir():
                continue
            journal = child / "journal.json"
            target = ""
            if journal.is_file():
                try:
                    with open(journal, "r", encoding="utf-8") as fh:
                        target = str(json.load(fh).get("root") or "")
                except (OSError, ValueError):
                    target = ""
            if target:
                installer = updater.Installer(target, str(child), log=self.log)
                notes.extend(installer.recover())
            else:
                shutil.rmtree(child, ignore_errors=True)
        return notes

    def cache_size(self) -> int:
        """在线缓存（manifest 存档 + 哈希缓存 + 暂存）占了多少字节。"""
        total = 0
        for base in (paths.cloud_dir(self.db_path), paths.cache_dir(self.db_path),
                     paths.local_dir(self.db_path),
                     paths.staging_root(self.db_path)):
            if not os.path.isdir(base):
                continue
            for dirpath, _dirnames, filenames in os.walk(base):
                for name in filenames:
                    try:
                        total += os.path.getsize(os.path.join(dirpath, name))
                    except OSError:
                        pass
        return total

    def clear_caches(self) -> int:
        """清掉哈希缓存与暂存（保留 sources.json 与云端 manifest 存档）。"""
        freed = 0
        for base in (paths.cache_dir(self.db_path),
                     paths.staging_root(self.db_path)):
            if not os.path.isdir(base):
                continue
            for dirpath, _dirnames, filenames in os.walk(base):
                for name in filenames:
                    try:
                        freed += os.path.getsize(os.path.join(dirpath, name))
                    except OSError:
                        pass
            shutil.rmtree(base, ignore_errors=True)
        paths.ensure_dirs(self.db_path)
        return freed

    def cleanup_staging(self) -> None:
        shutil.rmtree(paths.staging_root(self.db_path), ignore_errors=True)
        paths.ensure_dirs(self.db_path)

    # ------------------------------------------------------------------
    # 开发者认证
    # ------------------------------------------------------------------
    def account_info(self) -> dict:
        return {"uid": self.accounts.uid,
                "username": self.accounts.username,
                "nickname": self.accounts.nickname,
                "label": self.accounts.label,
                "saved": bool(self.accounts.uid)}

    def has_account(self) -> bool:
        return bool(self.accounts.uid)

    def login(self, username: str, password: str, *,
              remember: bool = True) -> dict:
        """登录并验证会话可用；成功后按需记住。"""
        account = LanzouAccount(base=self.account_base)
        account.login(username, password)
        folders = account.list_folders(-1)          # 顺手验证 cookie 真的能用
        self._account = account
        if remember:
            # 记住的是登录名（手机号/邮箱）：会话 ID 没法用来重新登录
            self.accounts.set(account.uid or "", password,
                              nickname=account.nickname or "",
                              username=username)
        self._log(f"蓝奏账号已登录（{mask_account(username) or '已认证'}，"
                  f"{len(folders)} 个根目录）", "SUCCESS")
        return {"uid": account.uid or "",
                "username": username,
                "label": self.accounts.label,
                "folders": len(folders)}

    def logout(self, *, forget: bool = True) -> None:
        self._account = None
        if forget:
            self.accounts.clear()
        self._log("已退出蓝奏账号", "INFO")

    def restore_account(self) -> bool:
        """启动时用记住的凭据静默登录。失败不抛异常，只是返回 False。"""
        if not self.accounts.uid:
            return False
        password = self.accounts.password()
        if not password:
            return False
        # 新格式用登录名（手机号/邮箱）。旧格式只有会话 ID —— 那不是账号，
        # 但有些网盘也认，就当兜底试一次，失败了再让人重新登录。
        candidates = [self.accounts.username] if self.accounts.username \
            else [self.accounts.uid]
        for username in candidates:
            try:
                account = LanzouAccount(base=self.account_base)
                account.login(username, password)
                self._account = account
                return True
            except OnlineError as exc:
                self._log(f"自动登录失败：{exc}", "WARNING")
        return False

    def _require_account(self) -> LanzouAccount:
        if self._account is None or not self._account.logged_in:
            if not self.restore_account():
                raise AuthError("需要先登录蓝奏账号",
                                hint="在「身份」里切换到开发者并完成认证。")
            if self._account is None:
                raise AuthError("登录状态异常",
                                hint="请重新登录蓝奏账号。")
        return self._account

    # ------------------------------------------------------------------
    # 发布
    # ------------------------------------------------------------------
    def rename_preset(self, old: str, new: str) -> None:
        """预设改名：把 sources.json 的绑定和本地缓存一起迁到新名字。

        不改的话，改名后云端路径/分享链接会“消失”（还挂在旧 key 上），
        玩家再点更新就找不到源了。
        """
        if not old or not new or old == new:
            return
        record = self.sources.get(old)
        if record:
            self.sources.put(new, record)
            self.sources.remove(old)
        for maker in (paths.cloud_manifest_path, paths.local_manifest_path):
            try:
                src = maker(self.db_path, old)
                dst = maker(self.db_path, new)
                if os.path.isfile(src):
                    # 目标名可能残留着已删除预设的旧缓存：覆盖掉
                    try:
                        os.unlink(dst)
                    except OSError:
                        pass
                    os.replace(src, dst)
            except OSError:
                pass
        try:
            src = paths.staging_dir(self.db_path, old)
            dst = paths.staging_dir(self.db_path, new)
            if os.path.isdir(src):
                shutil.rmtree(dst, ignore_errors=True)
                os.replace(src, dst)
        except OSError:
            pass

    def forget_preset(self, name: str) -> None:
        """预设被删除：把 sources / manifest 缓存 / staging 一起清掉。"""
        if not name:
            return
        try:
            self.sources.remove(name)
        except Exception:
            pass
        self._repair_plans.pop(name, None)
        for maker in (paths.cloud_manifest_path, paths.local_manifest_path):
            try:
                os.unlink(maker(self.db_path, name))
            except OSError:
                pass
        shutil.rmtree(paths.staging_dir(self.db_path, name), ignore_errors=True)

    def cloud_path_of(self, preset: str) -> str:
        return str(self.sources.get(preset).get("cloud_path") or "")

    def clear_source(self, preset: str) -> None:
        """解除一个预设的云端绑定（保留发布历史，但不再自动检查/发布）。"""
        record = self.sources.get(preset)
        if not record:
            return
        for key in ("cloud_path", "folder_id", "share_url", "share_password"):
            record.pop(key, None)
        record.pop("lanzou", None)
        self.sources.put(preset, record)
        self._drop_cloud_cache(preset)

    def set_cloud_path(self, preset: str, cloud_path: str) -> None:
        record = self.sources.get(preset)
        old_path = str(record.get("cloud_path") or "").strip()
        record["cloud_path"] = str(cloud_path or "").strip()
        record.pop("folder_id", None)
        self.sources.put(preset, record)
        if old_path != record["cloud_path"]:
            self._drop_cloud_cache(preset)

    def _remember_share(self, preset: str, share_url: str,
                        share_password: str = "") -> None:
        """把发布后拿到的分享链接同时记进 lanzou.url —— 来源页要显示它。

        只写 top-level 的 share_url 的话，发布完成卡片一关，开发者就再也
        找不到分享链接了（来源页读的是 lanzou.url）。
        """
        if not share_url:
            return
        record = self.sources.get(preset)
        record["share_url"] = str(share_url)
        record["share_password"] = str(share_password or "")
        lanzou = record.setdefault("lanzou", {})
        lanzou["url"] = str(share_url)
        lanzou["password"] = str(share_password or "")
        self.sources.put(preset, record)

    def _folder_of(self, preset: str, account: LanzouAccount) -> int:
        record = self.sources.get(preset)
        cloud_path = str(record.get("cloud_path") or "").strip()
        if not cloud_path:
            raise SourceError("还没有填云端路径",
                              hint="例如 /PulsesSwap/SSR预设包")
        folder = account.ensure_path(cloud_path)
        # 建目录期间可能已经有别的写入（分享链接/历史），写回前重新读一次，
        # 别拿网络请求之前的快照覆盖掉它们
        record = self.sources.get(preset)
        if record.get("folder_id") != folder:
            record["folder_id"] = folder
            self.sources.put(preset, record)
        return folder

    def _cloud_manifest_for_publish(self, preset: str, account: LanzouAccount,
                                    folder: int) -> dict:
        """实时读取云端 manifest；任何读取失败都中止，绝不以历史清单代替。"""
        # 云端计划必须来自本次在线读取；历史清单只用于恢复，不能作为发布依据。
        self._cloud_offline = False

        # 先看文件夹里到底有没有东西：新建的空文件夹根本不需要去抓分享页，
        # 抓了会走一遍「解析分享页 + 轮询直链」的重试链，表现就是一直"检查中"。
        try:
            files = account.list_files(folder)
        except OnlineError as exc:
            # 账号接口失败就是真的连不上：不再拿缓存冒充云端，
            # 否则用户会看到一份“看起来能发布”的计划，实际全是旧数据。
            self._log(f"列云端文件失败：{exc}", "ERROR")
            raise SourceError(f"云端连接失败：{exc}",
                              hint="检查网络后重试；不要用缓存计划发布。") from exc

        names = {str(f.get("name") or "").lower() for f in files}
        if not names or not any(is_manifest_name(name) for name in names):
            # 空目录，或只有半成品（没 manifest）→ 视为云端为空，
            # 让发布把本地全量传上去
            return manifest_mod.empty_manifest(preset)

        record = self.sources.get(preset)
        share_url = str(record.get("share_url") or "")
        share_password = str(record.get("share_password") or "")
        try:
            share = account.folder_share(folder)
            share_url = share.get("url") or share_url
            share_password = share.get("password") or share_password
            if share_url:
                self._remember_share(preset, share_url, share_password)
        except OnlineError as exc:
            self._log(f"取分享链接失败：{exc}", "WARNING")

        if share_url:
            try:
                reader = LanzouShare(share_url, share_password, log=self.log,
                                     sleep=self.sleep)
                data = self._fetch_manifest_bounded(reader)
                self._save_cloud_manifest(preset, data)
                return data
            except OnlineError as exc:
                self._log(f"读取云端 manifest 失败：{exc}", "WARNING")

        raise SourceError(
            "云端已经有文件，但读不到 manifest（分享页不可用）",
            hint="稍后重试；或确认这个文件夹的分享链接还能打开。不会用缓存假装成功。")

    def test_cloud_path(self, cloud_path: str) -> dict:
        """测试云端路径：连得上、文件夹建得出来、里面有几个文件。

        开发者只填云端路径（没有分享链接）时，「测试连接」走这条。
        """
        account = self._require_account()
        path = str(cloud_path or "").strip()
        if not path:
            raise SourceError("还没有填云端路径", hint="例如 test")
        folder = account.ensure_path(path)
        files = account.list_files(folder)
        names = {str(f.get("name") or "").lower() for f in files}
        self._log(f"云端路径可用：{path}（{len(files)} 个文件）", "SUCCESS")
        return {"path": path, "files": len(files),
                "has_manifest": any(is_manifest_name(name) for name in names)}

    # ------------------------------------------------------------------
    # 云端文件管理（管理面板用）
    # ------------------------------------------------------------------
    @staticmethod
    def _clean_cloud_path(path: str) -> str:
        parts = [p for p in str(path or "").replace("\\", "/").split("/") if p]
        return "/" + "/".join(parts) if parts else "/"

    def diagnose_network(self, preset: str = "") -> list[dict]:
        """按真实业务顺序探一遍网络：账号 → 目录 → 分享页 → manifest。"""
        import time as _time
        steps: list[dict] = []

        def run(name, fn):
            started = _time.monotonic()
            try:
                detail = fn() or ""
                steps.append({"name": name, "ok": True, "detail": str(detail),
                              "ms": int((_time.monotonic() - started) * 1000)})
            except Exception as exc:                    # noqa: BLE001
                steps.append({"name": name, "ok": False, "detail": str(exc),
                              "ms": int((_time.monotonic() - started) * 1000)})
            return steps[-1]["ok"]

        account = self._require_account()
        ok = run("账号会话", lambda: self.account_info().get("label", "已登录"))
        if not ok:
            return steps
        run("读取云端根目录", lambda: f"{len(account.list_folders(-1))} 个文件夹")
        record = self.sources.get(preset) if preset else {}
        folder = record.get("folder_id") if record else None
        path = str(record.get("cloud_path") or "") if record else ""
        if path:
            def locate_folder():
                nonlocal folder
                folder = account.find_path(path)
                if folder is None:
                    raise SourceError(f"预设目录不存在：{path}")
                return f"{path} · {len(account.list_files(int(folder)))} 个文件"
            located = run("读取预设目录", locate_folder)
        else:
            located = False
        if path and located:
            share = {}
            ok = run("取分享链接",
                     lambda: share.update(account.folder_share(int(folder))) or
                     share.get("url", ""))
            if ok and share.get("url"):
                def open_share():
                    reader = LanzouShare(share["url"], share.get("password", ""),
                                         log=self.log, sleep=self.sleep)
                    info = self._fetch_manifest_bounded(reader)
                    return f"{info.get('version', '')} · {len(info.get('files') or [])} 项"
                run("打开分享页并读取 manifest", open_share)
        run("账号容量", lambda: (account.quota() or {}).get("used", ""))
        return steps

    def cloud_browse(self, path: str = "") -> dict:
        """列出一个云端文件夹（不创建任何目录）。

        返回 folders/files 都是网盘接口的原样字段；界面只负责画树。
        """
        account = self._require_account()
        clean = self._clean_cloud_path(path)
        folder = account.find_path(clean)
        if folder is None:
            raise SourceError(
                f"云端文件夹不存在：{clean}",
                hint="检查路径拼写，或先在管理面板里新建这个文件夹。")
        folders = account.list_folders(folder)
        files = account.list_files(folder)
        return {"path": clean, "folder_id": folder,
                "folders": folders, "files": files}

    def cloud_share_path(self, path: str) -> dict:
        """按路径取云端文件夹的分享链接（不建目录、不改内容）。"""
        account = self._require_account()
        clean = self._clean_cloud_path(path)
        folder = account.find_path(clean)
        if folder is None:
            raise SourceError(f"云端文件夹不存在：{clean}")
        info = account.folder_share(folder)
        return {"path": clean, "url": info.get("url", ""),
                "password": info.get("password", "")}

    def cloud_delete(self, kind: str, obj_id: int) -> dict:
        """删除云端文件/文件夹（文件夹会连同里面内容一起删）。"""
        account = self._require_account()
        kind = "folder" if str(kind) == "folder" else "file"
        try:
            ok = (account.delete_folder(int(obj_id)) if kind == "folder"
                  else account.delete_file(int(obj_id)))
        except Exception as exc:                       # noqa: BLE001
            raise SourceError(f"删除失败：{exc}", hint="刷新后重试；文件夹里有文件时可能删不掉。") from exc
        if not ok:
            raise SourceError("云端没有确认删除", hint="刷新后重试，或到网页版里删。")
        self._log(f"已删除云端{'文件夹' if kind == 'folder' else '文件'} #{obj_id}", "SUCCESS")
        return {"ok": True, "kind": kind, "id": int(obj_id)}

    def cloud_mkdir(self, parent: str, name: str) -> dict:
        """在 parent 下新建一个文件夹，返回新路径。"""
        account = self._require_account()
        name = str(name or "").strip().strip("/")
        if not name or name in (".", "..") or any(
                ch in name for ch in '\\/:*?"<>|'):
            raise SourceError("文件夹名不合法",
                              hint="不能包含 \\ / : * ? \" < > |")
        parent_clean = self._clean_cloud_path(parent)
        folder = account.ensure_path(parent_clean)
        folder_id = account.ensure_folder(name, folder)
        path = (parent_clean.rstrip("/") + "/" + name) if parent_clean != "/" \
            else "/" + name
        self._log(f"已新建云端文件夹：{path}", "SUCCESS")
        return {"path": path, "folder_id": folder_id}

    def cloud_download(self, path: str, file_id: int, file_name: str,
                       dest_path: str, *, on_progress=None,
                       cancel=None) -> dict:
        """把云端目录里的一个文件下载到用户选择的位置。"""
        account = self._require_account()
        clean = self._clean_cloud_path(path)
        folder = account.find_path(clean)
        if folder is None:
            raise SourceError(f"云端文件夹不存在：{clean}")
        listed = account.list_files(folder)
        target = next((f for f in listed
                       if str(f.get("id")) == str(file_id)
                       and str(f.get("name")) == str(file_name)), None)
        if target is None:
            raise SourceError("云端文件已不存在或被改名，请刷新后重试")
        share = account.folder_share(folder)
        if not share.get("url"):
            raise SourceError("取不到这个目录的分享链接，无法下载")
        reader = LanzouShare(share["url"], share.get("password", ""),
                             log=self.log, sleep=self.sleep)
        found = None
        for item in reader.list_files():
            if str(item.get("name")) == str(file_name):
                found = item
                break
        if found is None:
            raise SourceError("分享页里找不到这个文件，可能刚被删除")
        dest = os.path.abspath(str(dest_path))
        os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
        expected = 0
        try:
            from .provider_lanzou import parse_size
            expected = parse_size(str(found.get("size") or "0"))
        except Exception:                            # noqa: BLE001
            pass

        def progress(done, total):
            if callable(on_progress):
                on_progress(done, total or expected, file_name)

        size = reader.download(found["file_id"], dest,
                               raw_id=found.get("raw_id"),
                               progress=progress, cancel=cancel,
                               expected_size=expected)
        self._log(f"已下载云端文件：{file_name}（{format_size(size)}）",
                  "SUCCESS")
        return {"path": dest, "size": size, "name": file_name,
                "message": f"已下载 {file_name}"}

    def cloud_upload(self, path: str, local_paths, *, on_item=None,
                     on_progress=None, cancel=None) -> dict:
        """把本地文件/文件夹上传到指定云端文件夹（开发者专用）。

        目录会保留相对层级；单个文件失败不终止整批，最后汇总 failed。
        """
        account = self._require_account()
        folder = account.ensure_path(self._clean_cloud_path(path))
        if callable(cancel) and cancel():
            raise CancelledError("已取消上传")
        jobs: list[tuple[str, int, str]] = []
        for raw in local_paths or []:
            src = os.path.abspath(str(raw))
            if os.path.isfile(src):
                jobs.append((src, folder, os.path.basename(src)))
            elif os.path.isdir(src):
                base = os.path.basename(src.rstrip(os.sep)) or "folder"
                for dirpath, dirnames, filenames in os.walk(src):
                    dirnames[:] = [d for d in dirnames
                                   if not d.startswith(".")]
                    rel = os.path.relpath(dirpath, src)
                    target = folder
                    if rel not in (".", ""):
                        target = account.ensure_path(
                            "/".join([str(path).strip("/"), base,
                                      rel.replace(os.sep, "/")]))
                    elif base:
                        target = account.ensure_folder(base, folder)
                    for filename in filenames:
                        if filename.startswith(".") or filename.endswith(".tmp"):
                            continue
                        full = os.path.join(dirpath, filename)
                        if not os.path.isfile(full):
                            continue
                        rel_name = (base + "/" + ("" if rel == "." else rel + "/")
                                    + filename)
                        jobs.append((full, target,
                                     rel_name.replace(os.sep, "/")))
            else:
                raise SourceError(f"本地路径不存在：{raw}")

        total_bytes = 0
        for full, _target, _rel in jobs:
            try:
                total_bytes += os.path.getsize(full)
            except OSError:
                pass
        done_bytes = 0
        uploaded = []
        failed = []
        for index, (full, target, rel) in enumerate(jobs, 1):
            if callable(cancel) and cancel():
                raise CancelledError("已取消上传")
            if callable(on_item):
                try:
                    on_item(index, len(jobs), rel, "start")
                except Exception:
                    pass
            base_bytes = done_bytes
            file_size = 0
            try:
                file_size = os.path.getsize(full)
            except OSError:
                pass

            def progress(sent, _length, _base=base_bytes):
                if callable(on_progress):
                    try:
                        on_progress(min(total_bytes, _base + int(sent)),
                                    max(1, total_bytes), rel)
                    except Exception:
                        pass

            try:
                info = account.upload(full, target, progress=progress)
                uploaded.append(info)
                done_bytes += file_size
            except CancelledError:
                raise
            except OnlineError as exc:
                failed.append((rel, str(exc)))
                done_bytes += file_size
            if callable(on_item):
                try:
                    on_item(index, len(jobs), rel, "done")
                except Exception:
                    pass
        self._log(f"云端上传完成：成功 {len(uploaded)} 项，失败 {len(failed)} 项",
                  "SUCCESS" if not failed else "WARNING")
        return {"uploaded": uploaded, "failed": failed,
                "bytes": done_bytes, "path": self._clean_cloud_path(path)}

    def account_quota(self) -> dict:
        """账号容量（尽力而为）。"""
        account = self._require_account()
        return account.quota() or {}

    def upload_count_today(self) -> int:
        """按本机发布记录估算今天上传了多少项（蓝奏没有公开的每日计数接口）。"""
        today = time.strftime("%Y-%m-%d")
        count = 0
        for record in (getattr(self.sources, "items", {}) or {}).values():
            for row in (record.get("history") or []):
                try:
                    stamp = float(row.get("at") or 0)
                    if time.strftime("%Y-%m-%d", time.localtime(stamp)) == today:
                        count += int(row.get("uploaded") or 0)
                except (TypeError, ValueError, OSError):
                    continue
        return count

    def probe_cloud(self) -> dict:
        """启动连通性探测：有保存的账号就静默恢复，再拉一次根目录。"""
        if not self.accounts.uid:
            return {"logged_in": False, "online": False, "quota": {}}
        restored = self._account is not None
        if not restored:
            restored = self.restore_account()
        if not restored:
            return {"logged_in": True, "online": False, "quota": {}}
        started = time.time()
        try:
            account = self._require_account()
            quota = account.quota() or {}
            folders = account.list_folders(-1)
            return {"logged_in": True, "online": True, "quota": quota,
                    "folders": len(folders),
                    "latency_ms": int((time.time() - started) * 1000)}
        except OnlineError as exc:
            self._log(f"云端连通性检测失败：{exc}", "WARNING")
            return {"logged_in": True, "online": False, "quota": {},
                    "error": str(exc)}

    def publish_plan(self, ref: PresetRef, *, on_phase=None) -> diff.Plan:
        """开发者侧：扫描本地 + 读云端 → 差异计划。"""
        def phase(text: str) -> None:
            if on_phase is not None:
                try:
                    on_phase(text)
                except Exception:                       # noqa: BLE001
                    pass

        phase("连接云端…")
        account = self._require_account()
        folder = self._folder_of(ref.name, account)
        phase("读取云端…")
        cloud = self._cloud_manifest_for_publish(ref.name, account, folder)
        cloud = self._sanitize_cloud(cloud)
        phase("扫描本地文件…")
        local = self.scan(ref)
        plan = diff.compare(local, cloud, role="developer",
                            app_version=self.app_version)
        local_theme = None
        theme_error = ""
        try:
            local_theme = self._local_theme(ref, local)
        except Exception as exc:                    # noqa: BLE001
            theme_error = str(exc)
        self._set_plan_theme(plan, cloud, local_theme, None, theme_error)
        # 开发者发布时，云端索引内容不必先下载；只按 manifest 引用比较 sha。
        cloud_ref = cloud.get("theme_index") or {}
        plan.theme_changed = bool(local_theme) and (
            themes_mod.file_sha256(local_theme)
            != str(cloud_ref.get("sha256") or ""))
        plan.theme_removed = bool((not local_theme) and cloud_ref)
        plan.theme_names = [str(item.get("name") or "")
                            for item in (local_theme or {}).get("themes") or []]
        if theme_error:
            plan.blocked.append(f"主题包索引不可用：{theme_error}")
        plan.cloud_name = plan.cloud_name or ref.name
        plan.offline = False
        plan._cloud_snapshot = json.dumps(cloud, sort_keys=True, ensure_ascii=False)
        plan._local_snapshot = json.dumps(local, sort_keys=True, ensure_ascii=False)
        return plan

    def publish(self, ref: PresetRef, plan: diff.Plan, selection,
                *, version: str, notes: str = "", min_app: str = "",
                on_item=None, on_progress=None,
                cancel=None, role: str = "developer") -> PublishResult:
        if str(role) != "developer":
            raise AuthError("只有开发者可以发布到云端")
        account = self._require_account()
        folder = self._folder_of(ref.name, account)
        if plan.offline:
            raise SourceError("不能执行离线缓存发布计划，请重新联网检查")
        entries = self.scan(ref)
        cloud = self._sanitize_cloud(self._cloud_manifest_for_publish(ref.name, account, folder))
        if getattr(plan, "_cloud_snapshot", None) is not None and (
                plan._cloud_snapshot != json.dumps(cloud, sort_keys=True, ensure_ascii=False)):
            raise SourceError("云端内容在检查后发生变化，请重新生成发布计划")
        if getattr(plan, "_local_snapshot", None) is not None and (
                plan._local_snapshot != json.dumps(entries, sort_keys=True, ensure_ascii=False)):
            raise SourceError("本地文件在检查后发生变化，请重新生成发布计划")
        if plan.theme_error:
            raise SourceError(f"主题包索引不可用，已停止发布：{plan.theme_error}")
        local_theme = self._local_theme(ref, entries)
        if bool(local_theme) != bool(plan.theme_local_sha):
            raise SourceError("主题包索引在检查后发生变化，请重新生成发布计划")
        if local_theme is not None and plan.theme_local_sha and (
                themes_mod.file_sha256(local_theme) != plan.theme_local_sha):
            raise SourceError("主题包索引在检查后发生变化，请重新生成发布计划")
        theme_payload = None
        preserve_theme = False
        cloud_theme_ref = cloud.get("theme_index") or {}
        if local_theme is not None:
            cloud_name = themes_mod.cloud_name(local_theme)
            # 即使索引未变化也带上很小的本地副本：发布器发现云端引用文件
            # 被外部删掉时能自愈，而不是把坏引用继续写给玩家。
            theme_payload = {
                "path": cloud_name,
                "data": themes_mod.dump_bytes(local_theme),
                "ref": themes_mod.manifest_ref(local_theme, cloud_name),
            }
            if not plan.theme_changed and cloud_theme_ref:
                preserve_theme = True
        staging = paths.staging_dir(self.db_path, ref.name)
        shutil.rmtree(staging, ignore_errors=True)
        os.makedirs(staging, exist_ok=True)
        publisher = Publisher(account, str(staging), ref.root,
                              log=self.log, cancel=cancel)
        try:
            result = publisher.publish(
                folder_id=folder, plan=plan, entries=entries,
                selection=selection, version=version, notes=notes,
                min_app=min_app, name=ref.name,
                previous_generation=plan.cloud_generation,
                previous_manifest=cloud if (
                    cloud.get("files") or cloud.get("theme_index")
                    or cloud.get("generation")) else None,
                theme_index=theme_payload, preserve_theme=preserve_theme,
                on_item=on_item, on_progress=on_progress)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

        self._log_fields("publish.result", preset=ref.name, ok=result.ok,
                         version=result.version, generation=result.generation,
                         uploaded=len(result.uploaded),
                         deleted=len(result.deleted),
                         failed=len(result.failed),
                         bytes=result.bytes_uploaded,
                         manifest_files=len((result.manifest or {}).get("files") or []))
        if result.ok:
            # 发布成功后本地版本也跟着走，下次一键发布不会回退成旧版本号
            try:
                self.update_index(ref, version=result.version)
            except OSError as exc:
                self._log(f"发布后更新本地 index.json 失败: {exc}", "WARNING")
            self._record_publish(ref.name, result, plan)
        return result

    def _record_publish(self, preset: str, result: PublishResult,
                        plan: diff.Plan) -> None:
        record = self.sources.get(preset)
        record["last_version"] = result.version
        record["last_generation"] = result.generation
        record["last_publish"] = int(time.time())
        if result.share_url:
            record["share_url"] = result.share_url
            record["share_password"] = result.share_password
            lanzou = record.setdefault("lanzou", {})
            lanzou["url"] = result.share_url
            lanzou["password"] = result.share_password
        history = list(record.get("history") or [])
        manifest = result.manifest or {}
        history.insert(0, {"version": result.version,
                           "generation": result.generation,
                           "at": int(time.time()),
                           "uploaded": len(result.uploaded),
                           "bytes": result.bytes_uploaded,
                           "theme": bool(manifest.get("theme_index")),
                           "notes": str(manifest.get("notes") or "")})
        record["last_notes"] = str(manifest.get("notes") or "")
        record["last_min_app"] = str(manifest.get("min_app") or "")
        record["history"] = history[:20]
        self.sources.put(preset, record)
        if result.manifest:
            self._save_cloud_manifest(preset, result.manifest)

    def _local_version(self, ref: PresetRef) -> str:
        index_file = os.path.join(ref.path, "index.json")
        try:
            with open(index_file, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            version = str(data.get("version") or "").strip()
            if version:
                return version
        except (OSError, ValueError):
            pass
        version_file = os.path.join(ref.path, "version.txt")
        try:
            with open(version_file, "r", encoding="utf-8") as fh:
                version = fh.read().strip()
            if version:
                return version
        except OSError:
            pass
        record = self.sources.get(ref.name)
        return str(record.get("last_version") or "v1.0.0")

    def repair_manifest_plan(self, ref: PresetRef) -> dict:
        """只读比对：云端全部文件名 vs 本地全部条目，供开发者确认后修复清单。"""
        account = self._require_account()
        record = self.sources.get(ref.name)
        cloud_path = str(record.get("cloud_path") or "").strip()
        if not cloud_path:
            raise SourceError("这个预设还没有绑定云端路径",
                              hint="先上传到云端或填写云端路径。")
        folder = account.find_path(cloud_path)
        if folder is None:
            raise SourceError("云端目录不存在，请检查绑定路径",
                              detail=cloud_path)
        try:
            cloud_files = account.list_files(folder)
        except OnlineError as exc:
            raise NetworkError(f"读取云端文件失败：{exc}",
                               retryable=True) from exc
        entries = self.scan(ref)
        version = self._local_version(ref)
        generation = int(record.get("last_generation") or 0) or 1
        plan = repair_mod.build_plan(
            entries, cloud_files, preset=ref.name, version=version,
            generation=generation,
            min_app=str(record.get("last_min_app") or ""))
        plan["cloud_path"] = cloud_path
        plan["folder_id"] = folder
        plan["_local_snapshot"] = json.dumps(entries, sort_keys=True,
                                             ensure_ascii=False)
        plan["_cloud_snapshot"] = json.dumps(
            [{"id": f.get("id"), "name": f.get("name")} for f in cloud_files],
            sort_keys=True, ensure_ascii=False)
        self._repair_plans[ref.name] = plan
        return plan

    def repair_manifest(self, ref: PresetRef) -> dict:
        """使用确认过的检查结果，只上传 manifest；任何变化都会拒绝。"""
        plan = self._repair_plans.pop(ref.name, None)
        if plan is None:
            plan = self.repair_manifest_plan(ref)
        if not plan.get("ok"):
            detail = "；".join(
                part for part in (
                    "缺少：" + ", ".join(plan.get("missing") or []) if plan.get("missing") else "",
                    "多出：" + ", ".join(plan.get("extra") or []) if plan.get("extra") else "",
                    "重复：" + ", ".join(plan.get("duplicates") or []) if plan.get("duplicates") else "",
                ) if part)
            raise SourceError(plan.get("message") or "云端与本地文件不匹配",
                              detail=detail,
                              hint="先核对云端文件，清理多余/缺失项后再试。")
        account = self._require_account()
        record = self.sources.get(ref.name)
        cloud_path = str(record.get("cloud_path") or "")
        folder = int(plan["folder_id"])
        # 上传前再列一次云端和本地：确认后任何变化都拒绝，防止覆盖错内容。
        entries = self.scan(ref)
        if plan.get("_local_snapshot") and plan["_local_snapshot"] != json.dumps(
                entries, sort_keys=True, ensure_ascii=False):
            raise SourceError("本地文件在确认后发生变化，请重新检查再修复")
        cloud_files = account.list_files(folder)
        cloud_snapshot = json.dumps(
            [{"id": f.get("id"), "name": f.get("name")} for f in cloud_files],
            sort_keys=True, ensure_ascii=False)
        if plan.get("_cloud_snapshot") and plan["_cloud_snapshot"] != cloud_snapshot:
            raise SourceError("云端文件在确认后发生变化，请重新检查再修复")
        fresh = repair_mod.build_plan(
            entries, cloud_files, preset=ref.name,
            version=str(plan.get("version") or self._local_version(ref)),
            generation=int(plan.get("generation") or 1),
            min_app=str(record.get("last_min_app") or ""))
        if not fresh.get("ok"):
            raise SourceError(fresh.get("message") or "云端文件在确认后发生变化",
                              detail="请重新检查后再修复。")
        staging = paths.staging_dir(self.db_path, ref.name)
        shutil.rmtree(staging, ignore_errors=True)
        os.makedirs(staging, exist_ok=True)
        publisher = Publisher(account, staging, ref.root, log=self.log)
        try:
            saved = publisher.repair_manifest(folder, fresh["manifest"], cloud_files)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        generation = int(saved.get("generation") or plan.get("generation") or 0)
        version = str(saved.get("version") or plan.get("version") or "")
        record["last_version"] = version
        record["last_generation"] = generation
        record["last_manifest_repair"] = int(time.time())
        history = list(record.get("history") or [])
        history.insert(0, {"version": version, "generation": generation,
                           "at": int(time.time()), "uploaded": 1,
                           "bytes": len(json.dumps(saved, ensure_ascii=False).encode("utf-8")),
                           "notes": "修复云端清单", "action": "repair"})
        record["history"] = history[:20]
        self.sources.put(ref.name, record)
        self._refresh_account_share(ref.name)
        self._save_cloud_manifest(ref.name, saved)
        self._log(f"云端清单已修复：{ref.name}（{len(saved.get('files') or [])} 个条目）",
                  "SUCCESS")
        return {"ok": True, "version": version, "generation": generation,
                "uploaded": [MANIFEST_NAME], "manifest": saved,
                "cloud_path": cloud_path,
                "message": f"云端清单已重建：{len(saved.get('files') or [])} 个文件名称一一对应"}

    def publish_history(self, preset: str) -> list[dict]:
        return list(self.sources.get(preset).get("history") or [])

    # ------------------------------------------------------------------
    def delete_local_extra(self, ref: PresetRef, entry: dict) -> bool:
        """把本地多余的文件送进回收站（界面在用户确认后调用）。"""
        target = os.path.join(ref.root, entry.get("target") or entry.get("path"))
        if not os.path.exists(target):
            return True
        ok = trash.delete(target)
        self._log(f"{'已删除' if ok else '删除失败'}：{os.path.basename(target)}",
                  "INFO" if ok else "ERROR")
        if ok:
            self.scan(ref)
        return ok

