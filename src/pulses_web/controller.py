"""无 UI 的应用控制器。

只调用现有核心（PresetManager / OnlineService / Installer / diff / settings），
不包含任何 tkinter / customtkinter 逻辑。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import threading
import time
import traceback
from collections import deque
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

from pulses import config
from pulses import themes as themes_mod
from pulses.core import paths
from pulses.managers import (
    AppSettings, PresetManager, RecentPacksManager, TaczWatcher,
)
from pulses.utils import safe_print

try:
    from online.service import OnlineService, PresetRef
    from online import diff
    HAS_ONLINE = True
except Exception:                       # 打包缺 online 时仍允许只读功能
    HAS_ONLINE = False
    OnlineService = None
    PresetRef = None
    diff = None


# 差异条目的“用户可读状态”。预设条目 / 枪包列表 / 差异列表共用同一套词：
#   cloud_only  只有云端有（玩家：缺失；开发者：云端多余）
#   local_only  只有本地有（玩家：多余；开发者：待上传）
#   changed     两边都有但内容不同
#   same        一致
#   blocked     无法自动处理
def _pm_is_group(pm, name: str) -> bool:
    """测试替身/旧 Manager 可能没有主题方法；默认按普通预设处理。"""
    fn = getattr(pm, "is_group", None)
    try:
        return bool(fn(name)) if callable(fn) else False
    except Exception:
        return False


def _pm_theme_state(pm, name: str) -> dict:
    fn = getattr(pm, "theme_state_of", None)
    try:
        return fn(name) if callable(fn) else {}
    except Exception:
        return {}


STATUS_CLOUD_ONLY = "cloud_only"
STATUS_LOCAL_ONLY = "local_only"
STATUS_CHANGED = "changed"
STATUS_SAME = "same"
STATUS_BLOCKED = "blocked"

STATUS_RANK = {
    STATUS_CLOUD_ONLY: 0,
    STATUS_CHANGED: 1,
    STATUS_LOCAL_ONLY: 2,
    STATUS_BLOCKED: 3,
    STATUS_SAME: 4,
}


def _size_text(size: float) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    value = float(size or 0)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{int(value)} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return "0 B"


def _diff_status(item) -> str:
    """把 DiffItem 归到上面那五类里。"""
    if diff is None:
        return STATUS_CHANGED
    action = getattr(item, "action", "")
    local = getattr(item, "local", None)
    cloud = getattr(item, "cloud", None)
    if action == diff.SKIP:
        return STATUS_SAME
    if action == diff.BLOCKED:
        return STATUS_BLOCKED
    if action in (diff.DELETE_LOCAL, diff.ASK_DELETE_LOCAL):
        return STATUS_LOCAL_ONLY
    if action == diff.DELETE_CLOUD:
        return STATUS_CLOUD_ONLY
    if action == diff.DOWNLOAD:
        return STATUS_CLOUD_ONLY if local is None else STATUS_CHANGED
    if action == diff.REPAIR:
        return STATUS_CHANGED
    if action == diff.UPLOAD:
        return STATUS_LOCAL_ONLY if cloud is None else STATUS_CHANGED
    return STATUS_CHANGED


def _locked(fn):
    """串行化会改状态的 controller 入口（RLock 允许内部递归调用）。"""
    from functools import wraps

    @wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self.lock:
            return fn(self, *args, **kwargs)
    return wrapper


class LogBus:
    """核心类需要的 `.log(message, level, verbose=...)` 接口。"""

    def __init__(self, controller):
        self.controller = controller

    def log(self, message, level="INFO", verbose=True):
        self.controller.add_log(message, level, verbose=verbose)


class AppController:
    def __init__(self, base_dir: Path | None = None, bus=None):
        self.bus = bus
        self.lock = threading.RLock()
        # 网络清单读取线程会在持有业务锁的任务等待期间写日志，不能复用业务锁。
        self._log_lock = threading.Lock()
        self.logs = deque(maxlen=1200)
        self.base_dir = Path(base_dir or self._load_database_path())
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.settings = AppSettings()
        self.settings.bind_database(self.base_dir)
        self.recent = RecentPacksManager(self.base_dir / ".global.json")
        self.pack_path: Path | None = None
        self.tacz_path: Path | None = None
        self.db_path: Path = self.base_dir
        self.preset_manager: PresetManager | None = None
        self.online = None
        self.watcher = None
        self.selected: str | None = None
        self.last_plan = None
        self.last_publish_plan = None
        self._plan_owner = None
        self._publish_owner = None
        self._plan_name = None
        # 每个预设最近一次检查的摘要（键 = 预设名）。用来给预设条目和枪包列表
        # 标“待更新 / 缺失 / 多余 / 变更”，不用等用户再点一次检查。
        self._checks: dict[str, dict] = {}
        # 每个预设最近一次上传/下载的结果：失败/取消后不能装作“已是最新”
        self._last_ops: dict[str, dict] = {}
        self._online_state_file = self.base_dir / ".online_state.json"
        self._load_online_state()
        self._rev = 0
        self._init_online()
        self.add_log(f"Pulses Swap Web {getattr(paths, 'VERSION', '')}",
                     "SUCCESS", verbose=False)

    @staticmethod
    def _load_database_path() -> Path:
        for cfg in (paths.BOOTSTRAP_FILE, paths.LEGACY_BOOTSTRAP_FILE):
            try:
                if cfg.exists():
                    data = json.loads(cfg.read_text(encoding="utf-8"))
                    raw = data.get("database_path")
                    if raw:
                        candidate = Path(raw).expanduser()
                        if candidate.exists() and candidate.is_dir():
                            return candidate
            except Exception:
                pass
        return paths.DEFAULT_DB_DIR

    # ------------------------------------------------------------------
    # 基础状态
    # ------------------------------------------------------------------
    @property
    def role(self):
        return "developer" if str(getattr(self.settings, "role", "player")) == "developer" else "player"

    def revision(self):
        with self.lock:
            self._rev += 1
            return self._rev

    def emit(self, kind, data=None, **kwargs):
        if self.bus is not None:
            self.bus.emit(kind, data, **kwargs)

    def _owner(self, name):
        return (str(name or ""), str(self.pack_path or ""),
                str(self.db_path or ""))

    def _clear_plans(self):
        self.last_plan = None
        self.last_publish_plan = None
        self._plan_owner = None
        self._publish_owner = None
        self._plan_name = None
        self._checks.clear()

    def _clear_current_plans(self):
        """只丢掉“当前选中预设”的计划，保留其它预设的检查结果。"""
        self.last_plan = None
        self.last_publish_plan = None
        self._plan_owner = None
        self._publish_owner = None
        self._plan_name = None

    def _plan_for(self, name):
        if self.last_plan is None or self._plan_owner != self._owner(name):
            return None
        return self.last_plan

    def _publish_for(self, name):
        if self.last_publish_plan is None or self._publish_owner != self._owner(name):
            return None
        return self.last_publish_plan

    def add_log(self, message, level="INFO", verbose=True):
        entry = {"time": time.strftime("%H:%M:%S"), "message": str(message),
                 "level": str(level), "verbose": bool(verbose)}
        with self._log_lock:
            self.logs.append(entry)
        self.emit("log.append", entry)

    def _log_snapshot(self):
        with self._log_lock:
            return list(self.logs)[-300:]

    def _init_online(self, db_path=None):
        self.online = None
        if not HAS_ONLINE:
            return
        try:
            self.online = OnlineService(
                db_path or self.db_path, log=LogBus(self).log,
                app_version=getattr(paths, "VERSION", ""),
                account_db=str(paths.DEFAULT_DB_DIR))
            for note in self.online.recover_all():
                self.add_log("在线：" + note, "INFO", verbose=True)
        except Exception as exc:
            self.add_log(f"在线模块初始化失败: {exc}", "ERROR")
            self.online = None

    def state(self):
        with self.lock:
            presets = []
            bound_names = set(self._bound_names()) if self.online else set()
            if self.preset_manager:
                for name, info in self.preset_manager.presets.items():
                    view = self._check_view(name)
                    group = _pm_is_group(self.preset_manager, name)
                    state = _pm_theme_state(self.preset_manager, name)
                    theme_names = []
                    outdated = False
                    if group:
                        try:
                            details = self.preset_manager.theme_details(name)
                            by_id = {item.get("id"): item.get("name")
                                     for item in details.get("themes") or []}
                            theme_names = [by_id.get(item, item)
                                           for item in state.get("themes") or []]
                            outdated = bool(details.get("outdated"))
                        except Exception:
                            theme_names = []
                    presets.append({
                        "name": name,
                        "version": info.get("version", ""),
                        "applied": bool(info.get("applied")),
                        "count": len(info.get("gunpacks") or {}),
                        "path": info.get("path", ""),
                        "bound": name in bound_names,
                        "pending": view["pending"],
                        "extra": view["extra"],
                        "needs_update": view["needs_update"],
                        "checked_at": view["checked_at"],
                        "check_summary": view["summary"],
                        "theme_changed": view.get("theme_changed", False),
                        "theme_removed": view.get("theme_removed", False),
                        "last_op": self._last_ops.get(name),
                        "group": group,
                        "theme_count": int(info.get("theme_count") or 0),
                        "theme_error": str(info.get("theme_error") or ""),
                        "applied_mode": state.get("mode", ""),
                        "applied_themes": theme_names,
                        "themes_outdated": outdated,
                    })
            gunpacks_view = self._gunpacks_with_status()
            account = self.online.account_info() if self.online else {}
            if account:
                account.pop("uid", None)
            plan = (self._plan_summary(self.last_plan)
                    if self.last_plan and self._plan_owner == self._owner(self.selected)
                    else None)
            if plan is not None:
                plan["preset"] = self._plan_name or self.selected
            return {
                "revision": self._rev,
                "version": getattr(paths, "VERSION", ""),
                "role": self.role,
                "database": str(self.db_path),
                "pack": {
                    "path": str(self.pack_path) if self.pack_path else "",
                    "name": self.pack_path.name if self.pack_path else "",
                    "tacz": str(self.tacz_path) if self.tacz_path else "",
                    "loaded": bool(self.preset_manager),
                },
                "presets": presets,
                "selected": self.selected,
                "gunpacks": gunpacks_view,
                "gunpack_summary": self._gunpack_summary(gunpacks_view),
                "online": {
                    "available": self.online is not None,
                    "account": account,
                    "binding": self._binding_state(),
                    "bound": self._bound_names(),
                    "bound_count": len(self._bound_names()),
                },
                "plan": plan,
                "publish_ready": bool(self._publish_owner == self._owner(self.selected)
                                     and self.last_publish_plan is not None),
                "recent": self.recent.get_all()[:8],
                "logs": self._log_snapshot(),
                "settings": self._settings_state(),
                "capabilities": {
                    "developer": self.role == "developer",
                    "online": self.online is not None,
                },
            }

    def _settings_state(self):
        s = self.settings
        return {
            "storage_mode": s.storage_mode,
            "role": s.role,
            "animations": bool(s.animations),
            "online_auto_check": bool(s.online_auto_check),
            "online_sync_clean": bool(s.online_sync_clean),
            "online_publish_preview": bool(s.online_publish_preview),
            "advanced_actions": bool(getattr(s, "advanced_actions", False)),
            "online_confirm_full": bool(s.online_confirm_full),
            "minimal_mode": bool(getattr(s, "minimal_mode", True)),
        }

    def _binding_state(self):
        if not self.online or not self.selected:
            return {}
        try:
            data = self.online.source_of(self.selected) or {}
            lanzou = data.get("lanzou") or {}
            return {
                "url": lanzou.get("url", ""),
                "password": lanzou.get("password", ""),
                "cloud_path": data.get("cloud_path", ""),
                "last_version": data.get("last_version", ""),
                "history": list(data.get("history") or [])[:10],
            }
        except Exception:
            return {}

    def gunpacks(self):
        if not self.preset_manager or not self.selected:
            return []
        try:
            raw = self.preset_manager.get_current_gunpacks_for_preset(self.selected)
        except Exception:
            return []
        out = []
        for name, info in (raw or {}).items():
            if isinstance(info, dict):
                out.append({"name": name, "path": name,
                            "type": info.get("type", ""),
                            "size": info.get("size", 0),
                            "file_count": info.get("file_count", 1),
                            "target": info.get("target", "")})
            else:
                out.append({"name": name, "path": name, "type": "zip",
                            "size": 0, "file_count": 1, "target": ""})
        return out

    def _load_online_state(self) -> None:
        try:
            raw = self._online_state_file.read_text(encoding="utf-8")
            data = json.loads(raw)
            if isinstance(data.get("last_ops"), dict):
                self._last_ops = data["last_ops"]
            # Checks belong to a particular live pack/local snapshot. Persisted names
            # alone cannot establish identity or freshness after restart.
            self._checks = {}
        except (OSError, ValueError, TypeError):
            pass

    def _save_online_state(self) -> None:
        try:
            self._online_state_file.write_text(json.dumps({
                "last_ops": self._last_ops, "checks": self._checks,
            }, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    def _record_op(self, name: str, ok: bool, action: str, message: str) -> None:
        self._last_ops[name] = {"ok": bool(ok), "action": action,
                                "message": str(message or ""),
                                "at": int(time.time())}
        self._save_online_state()

    def _store_check_from_plan(self, name: str, plan, summary: str = "",
                               same_paths=None) -> None:
        """把一次真实计划/发布结果写回检查缓存，让左栏与右侧用同一份数字。"""
        counts: dict[str, int] = {}
        by_name: dict[str, str] = {}
        same = set(same_paths or ())
        for item in getattr(plan, "items", []) or []:
            status = STATUS_SAME if item.path in same else _diff_status(item)
            counts[status] = counts.get(status, 0) + 1
            if item.display_name:
                by_name[item.display_name] = status
        cloud_rows = []
        for item in getattr(plan, "items", []) or []:
            if getattr(item, "local", None) is not None or getattr(item, "cloud", None) is None:
                continue
            cloud_rows.append({
                "name": item.display_name,
                "path": item.path,
                "type": "folder" if item.is_folder else "zip",
                "size": int(item.size or 0),
                "file_count": 0,
                "target": "",
            })
        self._checks[name] = {
            "role": self.role,
            "at": int(time.time()),
            "status_counts": counts,
            "by_name": by_name,
            "cloud_rows": cloud_rows,
            "summary": summary or (plan.summary() if plan is not None else ""),
            "theme_changed": bool(getattr(plan, "theme_changed", False)),
            "theme_removed": bool(getattr(plan, "theme_removed", False)),
            "theme_names": list(getattr(plan, "theme_names", []) or []),
        }
        self._save_online_state()

    def _check_view(self, name: str) -> dict:
        """某个预设最近一次检查的“给人看”的结果（没查过就返回空）。"""
        check = self._checks.get(name) or {}
        if not check or check.get("role") != self.role:
            return {"pending": 0, "extra": 0, "needs_update": False,
                    "checked_at": 0, "summary": "",
                    "theme_changed": False, "theme_removed": False,
                    "theme_names": []}
        counts = check.get("status_counts") or {}
        if self.role == "developer":
            pending = (counts.get(STATUS_LOCAL_ONLY, 0)
                       + counts.get(STATUS_CHANGED, 0))
            extra = counts.get(STATUS_CLOUD_ONLY, 0)
        else:
            pending = (counts.get(STATUS_CLOUD_ONLY, 0)
                       + counts.get(STATUS_CHANGED, 0))
            extra = counts.get(STATUS_LOCAL_ONLY, 0)
        theme_changed = bool(check.get("theme_changed"))
        theme_removed = bool(check.get("theme_removed"))
        return {"pending": pending, "extra": extra,
                "needs_update": bool(pending or extra
                                     or theme_changed or theme_removed),
                "checked_at": int(check.get("at") or 0),
                "summary": str(check.get("summary") or ""),
                "theme_changed": theme_changed,
                "theme_removed": theme_removed,
                "theme_names": list(check.get("theme_names") or [])}

    def _gunpacks_with_status(self) -> list[dict]:
        rows = self.gunpacks()
        check = self._checks.get(self.selected) or {}
        by_name = check.get("by_name") or {}
        existing = {str(row.get(key) or "").lower()
                    for row in rows for key in ("name", "path")}
        for row in rows:
            row["status"] = (by_name.get(row.get("name"))
                             or by_name.get(row.get("path")) or "")
        if self.preset_manager and self.selected and _pm_is_group(self.preset_manager, self.selected):
            try:
                details = self.preset_manager.theme_details(self.selected)
                membership = {item["name"]: item
                              for item in details.get("gunpacks") or []}
                for row in rows:
                    item = membership.get(row.get("name")) or {}
                    row["themes"] = list(item.get("themes") or [])
                    row["assigned"] = bool(item.get("assigned"))
            except Exception:
                pass
        # 检查结果里“云端有、本地没有”的条目也要出现在枪包列表，
        # 否则玩家只能看到缺失计数，看不到具体缺失了哪些枪包。
        for extra in check.get("cloud_rows") or []:
            name = str(extra.get("name") or "")
            path = str(extra.get("path") or "")
            keys = {value.lower() for value in (name, path) if value}
            if not keys or keys & existing:
                continue
            row = dict(extra)
            row["status"] = STATUS_CLOUD_ONLY
            rows.append(row)
            existing.update(keys)
        return rows

    def _gunpack_summary(self, rows=None) -> dict:
        """当前预设枪包按状态的计数，给列表图例用。"""
        out = {STATUS_CLOUD_ONLY: 0, STATUS_CHANGED: 0,
               STATUS_LOCAL_ONLY: 0, STATUS_BLOCKED: 0, STATUS_SAME: 0}
        for row in (rows if rows is not None else self._gunpacks_with_status()):
            status = row.get("status") or ""
            if status in out:
                out[status] += 1
        return out

    # ------------------------------------------------------------------
    # 整合包 / 预设
    # ------------------------------------------------------------------
    @_locked
    def open_pack(self, pack_path: str):
        root = Path(pack_path).expanduser().resolve()
        tacz = root / "tacz"
        if not tacz.is_dir():
            raise ValueError("未找到 tacz 文件夹，请选择整合包根目录")
        with self.lock:
            self.close_pack()
            self._clear_plans()
            self.pack_path = root
            self.tacz_path = tacz
            self.db_path = self.settings.get_db_path(root)
            self.db_path.mkdir(parents=True, exist_ok=True)
            self.preset_manager = PresetManager(
                self.db_path, LogBus(self), tacz, pack_name=root.name)
            self.recent.add(str(root), root.name)
            self._init_online(self.db_path)
            self.preset_manager.load_all_presets(use_cache=True)
            if not self.preset_manager.presets:
                self._create_default_preset()
            if not self.selected:
                applied = [n for n, i in self.preset_manager.presets.items()
                           if i.get("applied")]
                self.selected = applied[0] if applied else next(
                    iter(self.preset_manager.presets), None)
            self._start_watcher()
            self._rev += 1
            self.add_log(f"整合包已加载：{root.name}", "SUCCESS")
            return self.state()

    def _create_default_preset(self):
        pm = self.preset_manager
        if not pm or "default" in pm.presets:
            return
        if not pm.create_preset("default", "v1.0.0"):
            return
        gunpacks = pm._get_gunpacks_from_folder(self.tacz_path)
        pm.presets["default"]["gunpacks"] = gunpacks
        pm.presets["default"]["applied"] = True
        pm.current_preset = "default"
        dp = Path(pm.presets["default"]["path"])
        with open(dp / "index.json", "w", encoding="utf-8") as f:
            json.dump({"name": "default", "version": "v1.0.0",
                       "gunpacks": gunpacks, "applied": True,
                       "incremental_count": 0}, f, indent=2, ensure_ascii=False)
        pm.save_cache()

    @_locked
    def close_pack(self):
        self._stop_watcher()
        self.pack_path = None
        self.tacz_path = None
        self.preset_manager = None
        self.selected = None
        self._clear_plans()
        self._init_online(paths.DEFAULT_DB_DIR)

    @_locked
    def select_preset(self, name: str):
        if not self.preset_manager or name not in self.preset_manager.presets:
            raise ValueError("预设不存在")
        if self.selected != name:
            self._clear_current_plans()
        self.selected = name
        self._rev += 1
        return self.state()

    def _refresh_after_mutation(self):
        self._rev += 1
        return self.state()

    @_locked
    def refresh_preset(self, name: str):
        """重新扫描预设目录/tacz，刷新枪包列表（界面「刷新」按钮）。"""
        pm = self.preset_manager
        if not pm or name not in pm.presets:
            raise ValueError("预设不存在")
        info = pm.presets[name]
        from_tacz = bool(info.get("applied"))
        pm.update_preset_index(name, from_tacz=from_tacz)
        pm.reload_preset(name)
        self._checks.pop(name, None)
        self._rev += 1
        return self.state()

    @_locked
    def preset_details(self, name: str):
        pm = self.preset_manager
        if not pm or name not in pm.presets:
            raise ValueError("预设不存在")
        info = pm.presets[name]
        source = self.online.source_of(name) if self.online else {}
        lanzou = source.get("lanzou") or {}
        history = list(source.get("history") or [])
        group = _pm_is_group(self.preset_manager, name)
        themes_payload = {}
        if group:
            try:
                themes_payload = self.preset_manager.theme_details(name)
            except Exception as exc:            # noqa: BLE001
                themes_payload = {"group": True, "error": str(exc),
                                  "themes": [], "stats": {}}
        return {
            "name": name,
            "version": info.get("version", ""),
            "applied": bool(info.get("applied")),
            "count": len(info.get("gunpacks") or {}),
            "gunpacks": [str(k) for k in (info.get("gunpacks") or {})],
            "group": group,
            "themes": themes_payload,
            "cloud": {
                "url": lanzou.get("url", ""),
                "password": lanzou.get("password", ""),
                "cloud_path": source.get("cloud_path", ""),
                "last_version": source.get("last_version", ""),
                "history": history[:6],
            },
        }

    @_locked
    def reorder_presets(self, order: list[str]):
        """按界面拖拽后的顺序保存预设（顺序写进缓存，重启仍然有效）。"""
        pm = self.preset_manager
        if not pm:
            raise ValueError("请先加载整合包")
        names = [str(n) for n in (order or []) if str(n) in pm.presets]
        names += [n for n in pm.presets if n not in names]
        if names == list(pm.presets):
            return self.state()
        pm.presets = {n: pm.presets[n] for n in names}
        try:
            pm.save_cache()
        except Exception as exc:                     # noqa: BLE001
            self.add_log(f"保存预设顺序失败：{exc}", "WARNING")
        self._rev += 1
        return self.state()

    def cloud_download(self, path: str, file_id, file_name: str,
                       dest_path: str, ctx=None):
        if not self.online:
            raise RuntimeError("在线模块不可用")
        return self.online.cloud_download(
            path, file_id, file_name, dest_path,
            on_progress=(lambda done, total, name: ctx.progress(
                done / total * 100 if total else None, phase="download",
                message=f"下载 {name}", current=done, total=total))
            if ctx else None,
            cancel=(lambda: ctx.cancelled) if ctx else None)

    @_locked
    def repair_manifest_plan(self, name: str):
        """只读检查：云端/本地全部文件名是否一一对应。"""
        if self.role != "developer":
            raise PermissionError("只有开发者可以修复云端清单")
        if not self.online:
            raise RuntimeError("在线模块不可用")
        return self.online.repair_manifest_plan(self._ref(name))

    @_locked
    def repair_manifest(self, name: str, ctx=None):
        if self.role != "developer":
            raise PermissionError("只有开发者可以修复云端清单")
        if not self.online:
            raise RuntimeError("在线模块不可用")
        if ctx is not None:
            ctx.progress(5, phase="repair", message="正在比对云端与本地枪包名称…")
        out = self.online.repair_manifest(self._ref(name))
        self._checks.pop(name, None)
        self._clear_plans()
        self._rev += 1
        out["state"] = self.state()
        if ctx is not None:
            ctx.progress(100, phase="repair", message=out.get("message") or "修复完成")
        return out

    @_locked
    def detach_preset(self, name: str):
        """把已应用的预设从 tacz 收回（不删文件），之后才能导入/删除。"""
        pm = self.preset_manager
        if not pm or name not in pm.presets:
            raise ValueError("预设不存在")
        if not pm.presets[name].get("applied"):
            return self.state()
        if not pm.detach_preset(name):
            raise RuntimeError("收回失败，请查看日志")
        self._checks.pop(name, None)
        self._rev += 1
        return self.state()

    @_locked
    def import_gunpacks(self, name: str, paths: list[str], ctx=None):
        """把枪包文件/文件夹复制进预设（新建的预设本身是空的，需要这个入口）。"""
        pm = self.preset_manager
        if not pm or name not in pm.presets:
            raise ValueError("预设不存在")
        if pm.presets[name].get("applied"):
            raise ValueError("这个预设已经应用到游戏了，先收回再导入枪包")
        dest = Path(pm.presets[name]["path"])
        sources = [Path(p).expanduser() for p in (paths or []) if str(p or "").strip()]
        if not sources:
            raise ValueError("没有选择枪包文件")
        imported, skipped = [], []
        for index, src in enumerate(sources, 1):
            if ctx is not None:
                ctx.progress(index / len(sources) * 100, phase="import",
                             message=f"导入 {src.name}（{index}/{len(sources)}）",
                             current=index, total=len(sources))
            if not src.exists():
                skipped.append(f"{src.name}（不存在）")
                continue
            target = dest / src.name
            if target.exists():
                skipped.append(f"{src.name}（同名已存在）")
                continue
            try:
                if src.is_dir():
                    shutil.copytree(src, target)
                else:
                    shutil.copy2(src, target)
                imported.append(src.name)
            except Exception as exc:                 # 单个失败不拖垮整批
                self.add_log(f"导入 {src.name} 失败：{exc}", "WARNING")
                skipped.append(f"{src.name}（{exc}）")
        if imported:
            pm.update_preset_index(name)
            pm.save_cache()
            self._clear_current_plans()
            self._checks.pop(name, None)
            self._rev += 1
        if imported and skipped:
            message = f"导入 {len(imported)} 个，跳过 {len(skipped)} 个（同名或不存在）"
        elif imported:
            message = f"已导入 {len(imported)} 个枪包"
        else:
            message = "没有导入任何文件：同名已存在或路径无效"
        return {"imported": imported, "skipped": skipped,
                "message": message, "state": self.state()}

    @_locked
    def create_preset(self, name: str, version: str = "v1.0.0"):
        if not self.preset_manager:
            raise ValueError("请先加载整合包")
        if not self.preset_manager.create_preset(name, version):
            raise ValueError("创建预设失败，名称可能已存在或不合法")
        self.selected = name
        return self._refresh_after_mutation()

    @_locked
    def rename_preset(self, old: str, new: str):
        if not self.preset_manager:
            raise ValueError("请先加载整合包")
        if not self.preset_manager.rename_preset(old, new):
            raise ValueError("重命名失败")
        if self.online:
            try:
                self.online.rename_preset(old, new)
            except Exception:
                pass
        if self.selected == old:
            self.selected = new
        self._clear_plans()
        return self._refresh_after_mutation()

    @_locked
    def delete_preset(self, name: str):
        if not self.preset_manager:
            raise ValueError("请先加载整合包")
        if not self.preset_manager.delete_preset(name):
            raise ValueError("删除预设失败")
        if self.online:
            try:
                self.online.forget_preset(name)
            except Exception:
                pass
        if self.selected == name:
            self.selected = next(iter(self.preset_manager.presets), None)
        self._clear_plans()
        return self._refresh_after_mutation()

    @_locked
    def save_version(self, name: str, version: str):
        if not str(version or "").strip():
            raise ValueError("版本号不能为空")
        if not self.preset_manager or not self.preset_manager.update_preset_version(name, version):
            raise ValueError("版本保存失败")
        return self._refresh_after_mutation()

    @_locked
    def upgrade_group(self, name: str):
        pm = self.preset_manager
        if not pm:
            raise ValueError("请先加载整合包")
        details = pm.upgrade_group(name)
        self._rev += 1
        return {"group": details, "state": self.state()}

    @_locked
    def downgrade_group(self, name: str):
        pm = self.preset_manager
        if not pm:
            raise ValueError("请先加载整合包")
        details = pm.downgrade_group(name)
        self._rev += 1
        return {"group": details, "state": self.state()}

    def theme_details(self, name: str):
        pm = self.preset_manager
        if not pm:
            raise ValueError("请先加载整合包")
        return pm.theme_details(name)

    @_locked
    def save_themes(self, name: str, themes: list[dict],
                    revision: int | None = None):
        pm = self.preset_manager
        if not pm:
            raise ValueError("请先加载整合包")
        details = pm.save_themes(name, themes or [], expected_revision=revision)
        self._rev += 1
        return {"group": details, "state": self.state()}

    def _reapply_preset(self, name: str, ctx=None, full: bool = False):
        """按上次的主题选择恢复；没有选择或选择失效时完整加载。

        full=True 用于极简模式：预设组当普通预设整体替换，不恢复旧主题选择。
        """
        pm = self.preset_manager
        if not pm:
            return self.apply_preset(name, ctx)
        if full:
            try:
                return self.apply_preset(name, ctx, full=True)
            except TypeError:
                return self.apply_preset(name, ctx)
        if _pm_is_group(pm, name):
            state = _pm_theme_state(pm, name)
            if state.get("mode") == "themes" and state.get("themes"):
                try:
                    data = pm.theme_index(name)
                except Exception as exc:            # noqa: BLE001
                    self.add_log(
                        f"原主题选择已失效，改为完整加载「{name}」：{exc}",
                        "WARNING")
                    try:
                        restored = self.apply_preset(name, ctx, full=True)
                    except TypeError:
                        restored = self.apply_preset(name, ctx)
                    restored["restore_note"] = "原主题索引不可用，已完整加载全部枪包"
                    return restored
                else:
                    available = {str(item.get("id"))
                                 for item in (data.get("themes") or [])}
                    missing = [item for item in state["themes"]
                               if item not in available]
                    if missing:
                        self.add_log(
                            f"原主题包已被删除（{len(missing)} 个），改为完整加载「{name}」",
                            "WARNING")
                        try:
                            restored = self.apply_preset(name, ctx, full=True)
                        except TypeError:
                            restored = self.apply_preset(name, ctx)
                        restored["restore_note"] = "原主题包已被删除，已完整加载全部枪包"
                        return restored
                    else:
                        try:
                            return self.apply_preset(
                                name, ctx, themes=list(state["themes"]))
                        except TypeError:
                            # 测试替身/旧签名只接受 (name, ctx)
                            return self.apply_preset(name, ctx)
        try:
            return self.apply_preset(name, ctx, full=True)
        except TypeError:
            return self.apply_preset(name, ctx)

    @_locked
    def apply_preset(self, name: str, ctx=None, themes=None, full: bool = False):
        pm = self.preset_manager
        if not pm:
            raise ValueError("请先加载整合包")
        if not name or name not in pm.presets:
            raise ValueError("请选择预设")

        info = pm.presets[name]
        if not info.get("gunpacks"):
            try:                                        # 索引可能过期，先重扫一次
                pm.update_preset_index(name)
            except Exception:
                pass
            info = pm.presets[name]
        if not info.get("gunpacks"):
            raise ValueError("这个预设还没有枪包：先点「导入枪包」再加枪包，替换会把 tacz 清空")

        selection = None
        theme_ids: list[str] = []
        if _pm_is_group(pm, name) and not full and themes is not None:
            data = pm.theme_index(name)
            if data is None:
                raise ValueError("主题包索引不存在，请重新同步或改回普通预设")
            theme_ids = [str(item) for item in themes]
            if not theme_ids:
                raise ValueError("请至少选择一个主题包")
            names = themes_mod.union_gunpacks(data, theme_ids)
            if not names:
                raise ValueError("所选主题包没有包含任何枪包")
            selection = set(names)

        def progress(current, total, message=""):
            if ctx is not None:
                pct = (current / total * 100.0) if total else None
                ctx.progress(pct, phase="apply", message=message,
                             current=current, total=total)

        self._stop_watcher()
        try:
            ok = pm.apply_preset(name, progress, selection=selection,
                                 theme_ids=theme_ids, full=bool(full))
        finally:
            self._start_watcher()
        if not ok:
            raise RuntimeError("预设应用失败，请查看日志")
        try:
            pm.update_preset_index(pm.current_preset or name, from_tacz=True)
        except Exception:
            pass
        self.selected = name
        self._clear_current_plans()
        self._checks.pop(name, None)
        self._save_online_state()
        self._rev += 1
        return {"ok": True, "state": self.state()}

    # ------------------------------------------------------------------
    # 监视器
    # ------------------------------------------------------------------
    def _start_watcher(self):
        if not self.tacz_path or self.watcher is not None:
            return
        try:
            self.watcher = TaczWatcher(
                self.tacz_path,
                self._on_tacz_changed,
                log_manager=None)
            self.watcher.start()
        except Exception as exc:
            self.watcher = None
            self.add_log(f"启动监视器失败: {exc}", "WARNING")

    def _on_tacz_changed(self):
        """tacz 里增删枪包后，立即把当前已应用预设的索引写回并通知界面刷新。"""
        changed = []
        try:
            with self.lock:
                if not self.preset_manager:
                    return
                for name, info in self.preset_manager.presets.items():
                    if not info.get("applied"):
                        continue
                    before = set((info.get("gunpacks") or {}).keys())
                    if self.preset_manager.update_preset_index(name, from_tacz=True):
                        after = set((info.get("gunpacks") or {}).keys())
                        if before != after:
                            changed.append(name)
                        self._checks.pop(name, None)
                if changed:
                    self._rev += 1
        except Exception as exc:                     # noqa: BLE001
            self.add_log(f"刷新 TACZ 文件变更失败：{exc}", "WARNING")
        self.emit("watchdog.changed", {"tacz": str(self.tacz_path),
                                       "presets": changed})

    def _stop_watcher(self):
        try:
            if self.watcher:
                self.watcher.stop()
        except Exception:
            pass
        self.watcher = None

    # ------------------------------------------------------------------
    # 在线
    # ------------------------------------------------------------------
    def _require_online(self):
        if not self.online:
            raise RuntimeError("在线模块不可用")
        return self.online

    def _save_settings(self) -> None:
        if not self.settings.save():
            raise RuntimeError("设置保存失败，请检查数据库目录是否可写")

    @_locked
    def login(self, username: str, password: str, remember=True):
        data = self._require_online().login(username, password, remember=remember)
        # 登录只代表“有账号”，是否开发者由用户自己切换，避免玩家一登录就拿到发布权限
        self._save_settings()
        self._rev += 1
        return {"account": data, "state": self.state()}

    @_locked
    def logout(self, forget=True):
        if self.online:
            self.online.logout(forget=forget)
        self.settings.role = "player"
        self._save_settings()
        self._rev += 1
        return self.state()

    @_locked
    def switch_role(self, role: str):
        target = "developer" if str(role).startswith("dev") else "player"
        if target == "developer" and self.online and not self.online.has_account():
            raise ValueError("需要先登录蓝奏账号")
        self.settings.role = target
        self._save_settings()
        self._clear_plans()
        self._rev += 1
        return self.state()

    def test_source(self, url: str, password: str = ""):
        return self._require_online().test_source(url, password)

    def cloud_browse(self, path: str = ""):
        return self._require_online().cloud_browse(path)

    def cloud_mkdir(self, parent: str, name: str):
        return self._require_online().cloud_mkdir(parent, name)

    @_locked
    def cloud_upload(self, path: str, paths: list[str], ctx=None):
        """把本地文件/文件夹传到云端指定目录（开发者）。"""
        online = self._require_online()
        if self.role != "developer":
            raise PermissionError("只有开发者可以上传云端文件")
        if not paths:
            raise ValueError("没有选择要上传的文件")

        def on_progress(done, total, message=""):
            if ctx is not None:
                pct = (done / total * 100.0) if total else None
                ctx.progress(pct, phase="upload", message=f"上传 {message}",
                             current=done, total=total)

        result = online.cloud_upload(str(path or "/"), paths,
                                     on_progress=on_progress,
                                     cancel=(lambda: ctx.cancelled) if ctx else None)
        self._rev += 1
        return {"result": result, "state": self.state()}

    @_locked
    def cloud_delete(self, kind: str, obj_id: int, path: str = ""):
        if self.role != "developer":
            raise PermissionError("只有开发者可以删除云端文件")
        if kind == "folder":
            if not str(path or "").strip():
                raise ValueError("缺少云端目录路径，无法确认是否包含已绑定预设")
            from posixpath import normpath
            target = normpath("/" + str(path).replace("\\", "/").lstrip("/"))
            for name in self._bound_names():
                source = (self.online.source_of(name) or {}) if self.online else {}
                bound = str(source.get("cloud_path") or "").strip()
                if not bound:
                    continue
                bound = normpath("/" + bound.replace("\\", "/").lstrip("/"))
                if bound == target or bound.startswith(target.rstrip("/") + "/"):
                    raise ValueError(f"这个目录包含已绑定预设「{name}」；先解除绑定再删，避免预设指向空目录")
        out = self._require_online().cloud_delete(kind, obj_id)
        self._rev += 1
        return {"result": out, "state": self.state()}

    def cloud_path(self, name: str):
        return {"path": self._require_online().cloud_path_of(name)
                if self.preset_manager else ""}

    def cloud_quota(self):
        data = self._require_online().account_quota()
        used = float(data.get("used") or 0)
        total = float(data.get("total") or 0)
        return {"quota": {**data, "used": used, "total": total,
                          "used_text": _size_text(used),
                          "total_text": _size_text(total),
                          "percent": round(used / total * 100, 1) if total else 0}}

    def net_diagnose(self, preset: str = ""):
        online = self._require_online()
        steps = online.diagnose_network(preset or self.selected or "")
        for step in steps:
            self.add_log(f"网络诊断 · {step['name']}：{'通过' if step['ok'] else '失败'}"
                         f"（{step['ms']} ms）{step['detail']}",
                         "SUCCESS" if step["ok"] else "ERROR")
        return {"steps": steps}

    def cloud_share(self, path: str):
        return {"share": self._require_online().cloud_share_path(path)}

    def account_state(self):
        if not self.online:
            return {"available": False, "account": {}}
        info = self.online.account_info()
        info.pop("uid", None)
        return {"available": True, "account": info}

    def open_folder(self, path: str):
        import subprocess
        target = Path(str(path or "")).expanduser()
        if not target.exists():
            raise ValueError("文件夹不存在")
        try:
            if os.name == "nt":
                os.startfile(str(target))          # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(target)])
            else:
                subprocess.Popen(["xdg-open", str(target)])
        except Exception as exc:
            raise RuntimeError(f"无法打开文件夹：{exc}") from exc
        return {"path": str(target)}

    @_locked
    def open_import_folder(self, name: str):
        """“导入枪包”只打开文件夹：已应用打开 tacz，未应用打开预设目录。"""
        pm = self.preset_manager
        if not pm or name not in pm.presets:
            raise ValueError("预设不存在")
        info = pm.presets[name]
        applied = bool(info.get("applied"))
        target = self.tacz_path if applied else Path(info["path"])
        if not target or not Path(target).exists():
            raise ValueError("枪包文件夹不存在，请重新加载整合包")
        out = self.open_folder(str(target))
        out["kind"] = "tacz" if applied else "preset"
        return out

    def open_tacz(self):
        if not self.tacz_path:
            raise ValueError("还没有加载整合包")
        return self.open_folder(str(self.tacz_path))

    def clear_cache(self):
        if not self.online:
            raise RuntimeError("在线模块不可用")
        count = self.online.clear_caches()
        self._clear_plans()
        self._rev += 1
        self.add_log(f"已清理缓存：{count} 个文件", "SUCCESS")
        return {"cleared": count, "state": self.state()}

    @_locked
    def add_from_cloud(self, url: str, password: str = "", name: str = "",
                       ctx=None):
        """从分享链接创建预设并立即下载，全部由软件完成。"""
        if not self.online:
            raise RuntimeError("在线模块不可用")
        url = str(url or "").strip()
        if not url:
            raise ValueError("请填写分享链接")
        if not self.preset_manager:
            raise ValueError("请先加载整合包")
        info = self.online.inspect_share(url, password)
        preset_name = str(name or info.get("name") or "云端预设").strip()
        if not preset_name:
            preset_name = "云端预设"
        base = preset_name
        n = 1
        while preset_name in self.preset_manager.presets:
            n += 1
            preset_name = f"{base}-{n}"
        self.create_preset(preset_name)
        try:
            self.bind_source(preset_name, url, password)
            out = self.sync_auto(preset_name, ctx=ctx)
        except Exception:
            # 失败不留空预设，避免重试时出现 -2 / -3
            try:
                self.delete_preset(preset_name)
            except Exception:
                pass
            raise
        out["message"] = f"已从云端添加「{preset_name}」 · {out.get('message', '')}"
        return out

    @_locked
    def bind_source(self, name: str, url: str, password: str = "", cloud_path=""):
        data = self._require_online().bind(
            name, url, password, cloud_path=cloud_path)
        self._clear_plans()
        self._rev += 1
        return {"source": data, "state": self.state()}

    @_locked
    def unbind_source(self, name: str):
        self._require_online().unbind(name)
        self._clear_plans()
        self._rev += 1
        return self.state()

    def _ref(self, name: str):
        info = self.preset_manager.presets[name]
        # 已应用的预设，枪包实际在 tacz；检查/比对必须扫内容目录，
        # 否则会把“本地有 0 个枪包”误报成云端文件全部缺失。
        root = info["path"]
        roots = ()
        if info.get("applied") and self.tacz_path:
            root = str(self.tacz_path)
            # 预设组部分加载：未选枪包仍在父预设目录，检查时两个根都要扫。
            merged_roots = getattr(self.preset_manager, "_uses_merged_roots", None)
            if (_pm_is_group(self.preset_manager, name)
                    or (callable(merged_roots) and merged_roots(name))):
                roots = (info["path"],)
        return PresetRef(name=name, path=info["path"],
                         root=root, applied=bool(info.get("applied")),
                         roots=roots)

    @_locked
    def auto_check(self, ctx=None):
        """启动时检查：只查超过 15 分钟未检查的已绑定预设，复用缓存。"""
        if not getattr(self.settings, "online_auto_check", True):
            return {"checked": [], "state": self.state()}
        if not self.online or not self.preset_manager:
            return {"checked": [], "state": self.state()}
        names = self._bound_names()
        due = []
        now = time.time()
        for name in names:
            info = self.preset_manager.presets.get(name) or {}
            if info.get("applied"):
                # 已应用预设的文件在 tacz 里，普通 scan 看不到；启动时跳过，
                # 避免把“本地没有”误报成待下载。用户点一键更新会先收回再查。
                continue
            record = self.online.source_of(name) or {}
            if now - int(record.get("last_check") or 0) >= 900:
                due.append(name)
        for index, name in enumerate(due, 1):
            if ctx is not None and ctx.cancelled:
                break
            if ctx is not None:
                ctx.progress(index / max(1, len(due)) * 100, phase="check",
                             message=f"启动检查 {index}/{len(due)} · {name}",
                             current=index, total=len(due))
            try:
                self.check(name, ctx=ctx)
            except Exception as exc:
                self.add_log(f"启动检查跳过 {name}：{exc}", "WARNING")
        return {"checked": due, "state": self.state()}

    @_locked
    def check(self, name: str, ctx=None):
        online = self._require_online()
        if not self.preset_manager or name not in self.preset_manager.presets:
            raise ValueError("预设不存在")
        self._clear_current_plans()
        self._checks.pop(name, None)
        self._save_online_state()
        plan = online.check(
            self._ref(name), role=self.role, allow_cache=False, prefer_cache=False,
            on_phase=lambda text: ctx.progress(None, phase="check", message=text)
            if ctx else None)
        self.last_plan = plan
        self._plan_name = name
        self._plan_owner = self._owner(name)
        summary = self._plan_summary(plan)
        by_name = {}
        for entry in summary["items"]:
            by_name[entry["name"]] = entry["status"]
            tail = os.path.basename(str(entry["name"]).replace("\\", "/"))
            by_name.setdefault(tail, entry["status"])
        cloud_rows = []
        for entry in summary["items"]:
            if entry.get("status") != STATUS_CLOUD_ONLY:
                continue
            cloud_rows.append({
                "name": entry.get("name") or entry.get("path") or "",
                "path": entry.get("path") or "",
                "type": "folder" if entry.get("is_folder") else "zip",
                "size": int(entry.get("size") or 0),
                "file_count": 0,
                "target": "",
            })
        self._checks[name] = {
            "summary": summary["summary"],
            "counts": summary["counts"],
            "status_counts": summary["status_counts"],
            "by_name": by_name,
            "cloud_rows": cloud_rows,
            "version": plan.cloud_version,
            "clean": plan.is_clean,
            "offline": plan.offline,
            "at": int(time.time()),
            "role": self.role,
            "theme_changed": bool(getattr(plan, "theme_changed", False)),
            "theme_removed": bool(getattr(plan, "theme_removed", False)),
            "theme_names": list(getattr(plan, "theme_names", []) or []),
        }
        self._rev += 1
        return {"plan": summary, "state": self.state()}

    def _plan_summary(self, plan):
        if plan is None:
            return None
        items = []
        status_counts: dict[str, int] = {}
        for item in plan.items:
            status = _diff_status(item)
            status_counts[status] = status_counts.get(status, 0) + 1
            items.append({
                "path": item.path,
                "name": item.display_name,
                "action": item.action,
                "label": diff.ACTION_LABELS.get(item.action, item.action),
                "status": status,
                "size": item.size,
                "reason": item.reason,
                "checked": item.default_checked,
                "is_folder": item.is_folder,
            })
        return {
            "role": plan.role,
            "items": items,
            "counts": plan.counts(),
            "status_counts": status_counts,
            "summary": plan.summary(),
            "version": plan.cloud_version,
            "generation": plan.cloud_generation,
            "offline": plan.offline,
            "source_error": plan.source_error,
            "clean": plan.is_clean,
            "theme_changed": bool(getattr(plan, "theme_changed", False)),
            "theme_removed": bool(getattr(plan, "theme_removed", False)),
            "theme_error": str(getattr(plan, "theme_error", "") or ""),
        }

    @_locked
    def sync(self, name: str, selection=None, ctx=None):
        online = self._require_online()
        info = (self.preset_manager.presets.get(name)
                if self.preset_manager else {}) or {}
        if _pm_is_group(self.preset_manager, name) and info.get("applied"):
            raise ValueError(
                "预设组已经应用：请用「一键更新」自动收回并按原主题选择恢复；"
                "高级同步请先在详情里点「收回」")
        plan = self._plan_for(name)
        if plan is None:
            raise ValueError("当前差异计划不属于这个预设，请重新检查")
        if plan.offline:
            raise ValueError("云端暂时不可用，这是缓存计划，不能拿来同步；请联网后重新检查")
        planned = {i.path for i in plan.items if i.action not in ("skip", "blocked")}
        theme_changes = bool(getattr(plan, "theme_changed", False)
                             or getattr(plan, "theme_removed", False))
        if selection is None:
            selection = [i.path for i in plan.items
                         if i.action not in ("skip", "blocked")]
        else:
            selection = [p for p in selection if p in planned]
            if not selection and not theme_changes:
                raise ValueError("请至少勾选一项属于当前计划的文件")
        if ctx:
            def on_progress(done, total, index, count, entry):
                pct = (done / total * 100.0) if total else None
                name = str((entry or {}).get("path") or "")
                ctx.progress(pct, phase="sync",
                             message=f"下载 {index}/{count}  {name}",
                             current=done, total=total)

            def on_item(index, count, entry, status):
                name = str((entry or {}).get("path") or "")
                ctx.progress(None, phase="sync",
                             message=f"{status} · {name}",
                             current=index, total=count)
        else:
            on_progress = on_item = None
        # Consume before transfer: failure/cancellation may also change local files.
        self._clear_current_plans()
        self._checks.pop(name, None)
        self._save_online_state()
        try:
            result = online.sync(self._ref(name), plan, selection,
                                 on_item=on_item, on_progress=on_progress,
                                 cancel=(lambda: ctx.cancelled) if ctx else None)
        except Exception as exc:
            self._record_op(name, False, "sync", str(exc))
            self._rev += 1
            raise
        outcome = self._serialize(result)
        if self.preset_manager and name in self.preset_manager.presets:
            # 主题索引随同步落盘后，立即重读预设；否则界面仍用旧分组。
            reload_preset = getattr(self.preset_manager, "reload_preset", None)
            if callable(reload_preset):
                reload_preset(name)
        cancelled = bool(outcome.get("cancelled") or (ctx and ctx.cancelled))
        failed = len(outcome.get("failed") or [])
        ok = not cancelled and not failed and outcome.get("ok", True)
        message = ("同步已取消" if cancelled else
                   f"同步失败 · {failed} 项" if not ok else "所选项目同步完成")
        # A completed selection is not evidence of full equality; require a fresh check.
        self._record_op(name, ok, "sync", message + " · 请重新检查")
        self._rev += 1
        return {"result": outcome, "state": self.state()}

    @staticmethod
    def _next_version(value: str) -> str:
        """把 v1.0.4 递增为 v1.0.5；无法解析时给一个安全的新版本。"""
        import re
        m = re.match(r"^[vV]?(\d+)\.(\d+)\.(\d+)", str(value or ""))
        if not m:
            return "v1.0.1"
        major, minor, patch = (int(x) for x in m.groups())
        return f"v{major}.{minor}.{patch + 1}"

    def _bound_names(self) -> list[str]:
        if not self.online or not self.preset_manager:
            return []
        return [name for name in self.preset_manager.presets
                if self.online.is_bound(name)]

    def _batch_phase(self, ctx, index, total, label):
        if ctx is None:
            return
        pct = (index / total * 100.0) if total else None
        ctx.progress(pct, phase="batch",
                     message=f"{label} {index}/{total}" if index else label,
                     current=index, total=total)

    @_locked
    def sync_all_auto(self, ctx=None, full: bool = False):
        """玩家一键更新全部：所有已绑定预设逐个检查、下载、必要时替换。"""
        if self.role != "player":
            raise PermissionError("一键更新只适用于玩家身份")
        names = self._bound_names()
        if not names:
            raise ValueError("还没有绑定云端来源的预设")
        updated, unchanged, failed = [], [], []
        total = len(names)
        for i, name in enumerate(names, 1):
            if ctx is not None and ctx.cancelled:
                raise RuntimeError("操作已取消")
            self._batch_phase(ctx, i, total, f"更新 {name}")
            try:
                out = self.sync_auto(name, ctx=ctx, full=full)
                if out.get("ok") is False:
                    failed.append((name, out.get("message") or "更新未完成"))
                elif out.get("changed"):
                    updated.append(name)
                else:
                    unchanged.append(name)
            except Exception as exc:                 # 单个失败不阻塞其他预设
                failed.append((name, str(exc)))
                self.add_log(f"一键更新失败：{name} · {exc}", "ERROR")
        self._batch_phase(ctx, total, total, "更新完成")
        message = (f"更新完成 · 更新 {len(updated)} 个"
                   + (f" · 已是最新 {len(unchanged)} 个" if unchanged else "")
                   + (f" · 失败 {len(failed)} 个" if failed else ""))
        return {"result": {"ok": not failed, "updated": updated,
                           "unchanged": unchanged, "failed": failed},
                "state": self.state(), "message": message}

    @_locked
    def publish_all_auto(self, ctx=None, notes: str = "", full: bool = False):
        """开发者一键发布全部：所有已绑定预设自动计划、递增版本、上传。"""
        if self.role != "developer":
            raise PermissionError("只有开发者可以发布")
        names = self._bound_names()
        if not names:
            raise ValueError("还没有绑定云端来源的预设")
        published, unchanged, failed = [], [], []
        total = len(names)
        for i, name in enumerate(names, 1):
            if ctx is not None and ctx.cancelled:
                raise RuntimeError("操作已取消")
            self._batch_phase(ctx, i, total, f"发布 {name}")
            try:
                out = self.publish_auto(name, ctx=ctx, notes=notes, full=full)
                if out.get("changed"):
                    published.append(name)
                else:
                    unchanged.append(name)
            except Exception as exc:
                failed.append((name, str(exc)))
                self.add_log(f"一键发布失败：{name} · {exc}", "ERROR")
        self._batch_phase(ctx, total, total, "发布完成")
        message = (f"发布完成 · 发布 {len(published)} 个"
                   + (f" · 无变更 {len(unchanged)} 个" if unchanged else "")
                   + (f" · 失败 {len(failed)} 个" if failed else ""))
        return {"result": {"ok": not failed, "published": published,
                           "unchanged": unchanged, "failed": failed},
                "state": self.state(), "message": message}

    @_locked
    def sync_auto(self, name: str, ctx=None, full: bool = False):
        """玩家一键更新：收回已应用预设 → 检查/下载/清理 → 再自动替换。"""
        was_applied = bool(
            self.preset_manager and name in self.preset_manager.presets
            and self.preset_manager.presets[name].get("applied"))
        detached = False
        try:
            if was_applied:
                self._stop_watcher()
                try:
                    if not self.preset_manager.detach_preset(name):
                        raise RuntimeError("无法收回当前已应用的预设，已停止更新")
                    detached = True
                finally:
                    self._start_watcher()
            self.check(name, ctx=ctx)
            plan = self._plan_for(name)
            if plan is None:
                raise ValueError("没有生成差异计划")
            if plan.offline:
                raise ValueError("云端暂时不可用，已保留本地预设，请稍后重试")
            if ctx is not None and ctx.cancelled:
                raise RuntimeError("更新已取消")
            if plan.blocked:
                raise ValueError("；".join(plan.blocked))
            actions = {diff.DOWNLOAD, diff.REPAIR}
            if bool(getattr(self.settings, "online_sync_clean", True)):
                actions.add(diff.ASK_DELETE_LOCAL)
            selection = [i.path for i in plan.items if i.action in actions]
            blocked = [i for i in plan.items if i.action == diff.BLOCKED]
            if blocked:
                self.add_log(f"一键更新：{len(blocked)} 个文件无法自动处理，已跳过",
                             "WARNING")
            if not selection and not plan.has_theme_changes:
                if blocked:
                    raise ValueError(f"更新未完成：{len(blocked)} 个文件受限，无法自动处理")
                message = ("当前预设已是最新" if not plan.has_changes
                           else "没有可自动处理的安全项；如确需删除本地多余，请开启高级操作")
                self.add_log(f"一键更新：{message}", "SUCCESS", verbose=False)
                self._record_op(name, True, "sync", message)
                if detached:
                    restored = self._reapply_preset(name, ctx, full=full)
                    return {"result": None, "state": restored["state"],
                            "changed": 0, "message": message}
                return {"result": None, "state": self.state(),
                        "changed": 0, "message": message}
            out = self.sync(name, selection, ctx)
            applied = False
            applied_out = {}
            if was_applied:
                applied_out = self._reapply_preset(name, ctx, full=full)
                out["state"] = applied_out["state"]
                applied = True
            out["applied"] = applied
            result = out.get("result") or {}
            out["changed"] = (len(result.get("installed") or [])
                              + len(result.get("removed") or [])
                              + int(bool(result.get("theme_installed")
                                         or result.get("theme_removed"))))
            failed_items = len(result.get("failed") or [])
            cancelled = bool(result.get("cancelled") or (ctx and ctx.cancelled))
            out["ok"] = not cancelled and failed_items == 0 and result.get("ok", True)
            label = "更新已取消" if cancelled else "更新完成" if out["ok"] else "更新未完成"
            out["message"] = (f"{label} · 实际变更 {out['changed']} 项"
                              + (" · 已重新替换" if applied else "")
                              + (f" · {applied_out.get('restore_note')}"
                                 if applied_out.get("restore_note") else "")
                              + (f" · 失败 {failed_items} 项" if failed_items else "")
                              + " · 请重新检查")
            self._record_op(name, out["ok"], "sync", out["message"])
            out["state"] = self.state()
            return out
        except Exception as exc:
            self._record_op(name, False, "sync", str(exc))
            if detached:
                # 中途失败也要把 tacz 恢复成可用状态（可能包含已下载的部分）
                try:
                    self._reapply_preset(name, ctx, full=full)
                except Exception as restore_exc:
                    self.add_log(f"更新失败后恢复 tacz 也失败：{restore_exc}",
                                 "ERROR")
            raise

    @_locked
    def publish_auto(self, name: str, ctx=None, notes: str = "",
                     version: str = "", full: bool = False):
        """开发者一键发布：收回已应用预设 → 自动计划/递增版本/上传 → 再应用。

        notes: 给玩家看的更新说明；留空时自动写“一键发布 · 上传 N 项”。
        """
        if self.role != "developer":
            raise PermissionError("只有开发者可以发布")
        was_applied = bool(
            self.preset_manager and name in self.preset_manager.presets
            and self.preset_manager.presets[name].get("applied"))
        detached = False
        try:
            if was_applied:
                self._stop_watcher()
                try:
                    if not self.preset_manager.detach_preset(name):
                        raise RuntimeError("无法收回当前已应用的预设，已停止发布")
                    detached = True
                finally:
                    self._start_watcher()
            self.publish_plan(name, ctx=ctx)
            plan = self._publish_for(name)
            if plan is None:
                raise ValueError("没有生成发布计划")
            if plan.offline:
                raise ValueError("云端读取失败，已拒绝用缓存计划发布")
            if ctx is not None and ctx.cancelled:
                raise RuntimeError("发布已取消")
            if plan.blocked:
                raise ValueError("；".join(plan.blocked))
            # 安全默认：只上传新增/变更，不自动删除云端多余文件。
            selection = [i.path for i in plan.items if i.action == diff.UPLOAD]
            extras = [i for i in plan.items if i.action == diff.DELETE_CLOUD]
            theme_changes = bool(getattr(plan, "theme_changed", False)
                                 or getattr(plan, "theme_removed", False))
            if extras:
                self.add_log(f"一键发布：云端多余 {len(extras)} 项已保留",
                             "INFO")
            if not selection and not theme_changes:
                blocked = [i for i in plan.items if i.action == diff.BLOCKED]
                if blocked:
                    raise ValueError(f"发布未完成：{len(blocked)} 个文件受限，无法自动上传")
                message = ("已是最新，无需发布" if not extras
                           else "云端多余文件已保留，没有需要上传的内容")
                self.add_log(f"一键发布：{message}", "SUCCESS", verbose=False)
                self._record_op(name, True, "publish", message)
                if detached:
                    restored = self._reapply_preset(name, ctx, full=full)
                    return {"result": None, "state": restored["state"],
                            "changed": 0, "message": message}
                return {"result": None, "state": self.state(),
                        "changed": 0, "message": message}
            base_version = plan.cloud_version or (
                self.preset_manager.presets[name].get("version")
                if self.preset_manager and name in self.preset_manager.presets
                else "")
            version = str(version or "").strip() or self._next_version(base_version)
            default_notes = (f"一键发布 · 上传 {len(selection)} 项"
                             if selection else "主题包配置更新")
            out = self.publish(name, version,
                               str(notes or "").strip() or default_notes,
                               "", selection, ctx)
            result = out.get("result")
            if isinstance(result, dict) and not result.get("ok", True):
                raise RuntimeError("发布未完成，请查看日志")
            if was_applied:
                applied_out = self._reapply_preset(name, ctx, full=full)
                out["state"] = applied_out["state"]
            restore_note = (applied_out.get("restore_note")
                            if was_applied else "")
            out["changed"] = len(selection) + (1 if theme_changes else 0)
            if selection:
                out["message"] = f"发布完成 · {version} · {len(selection)} 项"
            else:
                out["message"] = f"发布完成 · {version} · 主题包已更新"
            if restore_note:
                out["message"] += f" · {restore_note}"
            self._record_op(name, True, "publish", out["message"])
            out["state"] = self.state()
            return out
        except Exception as exc:
            self._record_op(name, False, "publish", str(exc))
            if detached:
                try:
                    self._reapply_preset(name, ctx, full=full)
                except Exception as restore_exc:
                    self.add_log(f"发布失败后恢复 tacz 也失败：{restore_exc}",
                                 "ERROR")
            raise

    @_locked
    def publish_new(self, name: str, ctx=None, cloud_path: str = "",
                    version: str = "", notes: str = ""):
        """首次上传：可指定云端文件夹、版本与说明，按标准步骤初始化。"""
        pm = self.preset_manager
        info = (pm.presets.get(name) if pm else None) or {}
        if not info.get("gunpacks"):
            if pm:
                try:
                    pm.update_preset_index(name)
                except Exception:
                    pass
                info = pm.presets.get(name) or {}
            if not info.get("gunpacks"):
                raise ValueError("这个预设还没有枪包：先点「导入枪包」，再上传到云端")
        if self.role != "developer":
            raise PermissionError("只有开发者可以发布")
        if not self.preset_manager or name not in self.preset_manager.presets:
            raise ValueError("预设不存在")
        if self.online.is_bound(name):
            if str(cloud_path or "").strip():
                current = str((self.online.source_of(name) or {}).get("cloud_path") or "")
                if current.rstrip("/") != str(cloud_path).rstrip("/"):
                    raise ValueError("这个预设已经绑定云端了：要换目录请先解除绑定")
            return self.publish_auto(name, ctx=ctx, notes=notes, version=version)
        source = self.online.source_of(name) or {}
        chosen = str(cloud_path or source.get("cloud_path") or "").strip()
        if not chosen:
            safe = str(name).replace("/", "-").strip() or "预设"
            chosen = f"/PulsesSwap/{safe}"
        # 规范化：统一斜杠、去掉空段与首尾空白
        parts = [seg.strip() for seg in chosen.replace("\\", "/").split("/") if seg.strip()]
        if not parts:
            raise ValueError("云端文件夹名不能为空")
        if any(set(seg) & set(':*?"<>|') for seg in parts):
            raise ValueError("云端文件夹名里不能有 \\ / : * ? \" < > |")
        cloud_path = "/" + "/".join(parts)
        self.add_log(f"初始化上传：预设「{name}」→ 云端 {cloud_path}", "INFO")
        self.add_log("步骤 1/6：校验本地枪包", "INFO", verbose=True)
        try:
            ref = self._ref(name)
            entries = self.online.scan(ref)
            self.add_log(f"步骤 2/6：本地清单已生成（{len(entries)} 个文件）",
                         "INFO", verbose=True)
        except Exception as exc:
            self.add_log(f"本地清单生成失败：{exc}", "WARNING")
        # 先把云端路径绑定到该预设；发布成功后 _remember_share 会补上分享链接。
        self.add_log(f"步骤 3/6：绑定云端路径 {cloud_path}", "INFO", verbose=True)
        self.bind_source(name, "", "", cloud_path=cloud_path)
        try:
            self.add_log("步骤 4/6：检查云端并初始化 manifest", "INFO")
            out = self.publish_auto(name, ctx=ctx, notes=notes, version=version)
        except Exception:
            # 上传失败且还没生成分享链接：把刚写进去的空绑定撤掉，避免残留
            record = self.online.source_of(name) or {}
            if not (record.get("lanzou") or {}).get("url"):
                try:
                    self.online.unbind(name)
                except Exception:
                    pass
            raise
        if not out.get("changed"):
            message = str(out.get("message") or "")
            if "最新" in message or "无需发布" in message or "没有需要上传" in message:
                return out                      # 云端已一致，不算失败
            raise ValueError("云端还没有这个预设的内容可传：先导入枪包，再上传")
        self.add_log("步骤 6/6：回写分享链接与发布记录", "INFO", verbose=True)
        out["message"] = (out.get("message", "上传完成")
                          + f" · 云端 {cloud_path} · 分享链接在「管理 → 云端来源」可复制")
        out["cloud_path"] = cloud_path
        return out

    @_locked
    def publish_plan(self, name: str, ctx=None):
        online = self._require_online()
        if self.role != "developer":
            raise PermissionError("只有开发者可以发布")
        self._clear_current_plans()
        self._checks.pop(name, None)
        self._save_online_state()
        plan = online.publish_plan(
            self._ref(name),
            on_phase=lambda text: ctx.progress(None, phase="publish", message=text)
            if ctx else None)
        self.last_publish_plan = plan
        self.last_plan = plan
        self._publish_owner = self._owner(name)
        self._plan_owner = self._owner(name)
        self._plan_name = name
        self._store_check_from_plan(name, plan)
        self._rev += 1
        return {"plan": self._plan_summary(plan), "state": self.state()}

    @_locked
    def publish(self, name: str, version: str, notes="", min_app="",
                selection=None, ctx=None):
        online = self._require_online()
        if self.role != "developer":
            raise PermissionError("只有开发者可以发布")
        self.add_log(f"发布准备：预设「{name}」", "INFO")
        self.add_log("读取云端 manifest 与本地文件…", "INFO", verbose=True)
        plan = self._publish_for(name)
        if plan is None:
            raise ValueError("发布计划已过期，请重新生成")
        if plan.offline:
            raise ValueError("云端暂时不可用，这是缓存计划，不能用来发布；请联网后重新检查")
        uploads = sum(1 for i in plan.items if i.action == "upload")
        extras = sum(1 for i in plan.items if i.action == "delete_cloud")
        self.add_log(f"差异计划：待上传 {uploads} 项、云端多余 {extras} 项",
                     "INFO", verbose=True)
        planned = {i.path for i in plan.items if i.action not in ("skip", "blocked")}
        if selection is None:
            selection = [i.path for i in plan.items
                         if i.action not in ("skip", "blocked")]
        else:
            selection = [p for p in selection if p in planned]
            theme_changes = bool(getattr(plan, "theme_changed", False)
                                 or getattr(plan, "theme_removed", False))
            if not selection and not theme_changes:
                raise ValueError("请至少勾选一项属于当前计划的文件；空选择不会发布")
        self._clear_current_plans()
        self._checks.pop(name, None)
        self._save_online_state()
        result = online.publish(
            self._ref(name), plan, selection, version=version,
            notes=notes, min_app=min_app,
            cancel=(lambda: ctx.cancelled) if ctx else None,
            on_progress=(lambda current, total, message="": ctx.progress(
                current / total * 100 if total else None, phase="publish",
                message=message, current=current, total=total))
            if ctx else None,
            role=self.role)
        def _get(key, default):
            if isinstance(result, dict):
                return result.get(key, default)
            return getattr(result, key, default)
        if _get("ok", False) and self.preset_manager:
            info = self.preset_manager.presets.get(name)
            if info is not None:
                info["version"] = str(_get("version", version) or version)
        self.add_log(f"发布结束：上传 {len(_get('uploaded', []))} 项、"
                     f"删除 {len(_get('deleted', []))} 项、失败 {len(_get('failed', []))} 项",
                     "SUCCESS" if _get('ok', False) else "WARNING")
        # Selected publication does not prove full equality; leave comparison unverified.
        self._rev += 1
        return {"result": self._serialize(result), "state": self.state()}

    @staticmethod
    def _serialize(value):
        if is_dataclass(value):
            return asdict(value)
        if hasattr(value, "__dict__"):
            return {k: v for k, v in value.__dict__.items()
                    if not k.startswith("_")}
        return value

    @_locked
    def set_database(self, path: str):
        target = Path(path).expanduser().resolve()
        target.mkdir(parents=True, exist_ok=True)
        with self.lock:
            self.base_dir = target
            self.settings.bind_database(target)
            self.db_path = target
            if self.pack_path is not None:
                self.open_pack(str(self.pack_path))
            else:
                self._init_online(target)
            self._rev += 1
            self.add_log(f"数据库已切换：{target}", "SUCCESS")
            return self.state()

    @_locked
    def update_settings(self, patch: dict):
        allowed = {"animations", "online_auto_check", "online_sync_clean",
                   "online_publish_preview", "advanced_actions",
                   "online_confirm_full", "storage_mode", "minimal_mode"}
        for key, value in (patch or {}).items():
            if key in allowed:
                setattr(self.settings, key, value)
        self._save_settings()
        self._rev += 1
        return self.state()

    def recent_packs(self):
        return self.recent.get_all()[:12]

    def open_recent(self, path: str):
        return self.open_pack(path)
