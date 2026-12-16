"""
数据层：设置 / 日志 / 引导 / 最近 / 监控 / 预设
（由单文件按分区拆分而来，逻辑未改动）
"""
from __future__ import annotations

import ctypes
try:                      # ctypes.wintypes 在非 Windows 上会抛 ValueError
    import ctypes.wintypes
except Exception:
    ctypes.wintypes = None
import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import zipfile
from datetime import datetime
from pathlib import Path
from tkinter import *
from tkinter import filedialog

import customtkinter as ctk

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    HAS_DND = True
except ImportError:
    HAS_DND = False
    TkinterDnD = None
    DND_FILES = None

try:
    from watchdog.events import FileSystemEventHandler
    from watchdog.observers import Observer
    HAS_WATCHDOG = True
except ImportError:
    HAS_WATCHDOG = False
    Observer = None
    FileSystemEventHandler = object

from . import config
from . import themes as themes_mod
from .config import *
from .utils import *
from .animation import apply_animations_setting
from . import config
from .utils import *



# ==================== 设置管理 ====================
class AppSettings:
    def __init__(self):
        self.storage_mode = "isolated"
        self.animations = True
        self.role = "player"
        self.online_auto_check = True
        # 同步时要不要顺手删掉本地多余枪包（默认完全同步；删除走回收站）
        self.online_sync_clean = True
        # 用户是否在设置里显式改过这一项。旧版本没有这个标记，
        # 升级时把旧的默认 false 迁移成新的默认 true。
        self.online_sync_clean_set = False
        # 开发者发布前要不要先看差异清单（默认直接发）
        self.online_publish_preview = False
        # 高级操作：显示手动差异选择、版本号/发布说明等；默认关闭。
        self.advanced_actions = False
        # 批量/完整更新前二次确认（高级选项；一键操作不弹确认）
        self.online_confirm_full = True
        # 极简模式（默认开）：不展示主题包，预设组按普通预设整体替换。
        self.minimal_mode = True
        self._settings_file: Path | None = None

    def bind_database(self, db_path: Path):
        self._settings_file = db_path / ".settings.json"
        self.load()
        apply_animations_setting(self.animations)

    def load(self):
        if self._settings_file and self._settings_file.exists():
            try:
                with open(self._settings_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                self.storage_mode = data.get('storage_mode', 'isolated')
                self.role = data.get('role', 'player')
                self.animations = bool(data.get('animations', True))
                self.online_auto_check = bool(
                    data.get('online_auto_check', True))
                raw_clean = bool(data.get('online_sync_clean', True))
                explicit = bool(data.get('online_sync_clean_set', False))
                if not explicit and 'online_sync_clean' in data:
                    # 旧版本的 false 只是默认值，不是用户选择；升级后按新默认
                    self.online_sync_clean = True
                else:
                    self.online_sync_clean = raw_clean
                self.online_sync_clean_set = explicit
                self.online_publish_preview = bool(
                    data.get('online_publish_preview', False))
                self.advanced_actions = bool(
                    data.get('advanced_actions', False))
                self.online_confirm_full = bool(
                    data.get('online_confirm_full', True))
                self.minimal_mode = bool(data.get('minimal_mode', True))
            except Exception:
                pass

    def save(self) -> bool:
        if not self._settings_file:
            return False
        try:
            self._settings_file.parent.mkdir(parents=True, exist_ok=True)
            with open(self._settings_file, 'w', encoding='utf-8') as f:
                json.dump({'storage_mode': self.storage_mode,
                           'role': self.role,
                           'animations': self.animations,
                           'online_auto_check': self.online_auto_check,
                           'online_sync_clean': self.online_sync_clean,
                           'online_sync_clean_set': self.online_sync_clean_set,
                           'online_publish_preview': self.online_publish_preview,
                           'advanced_actions': self.advanced_actions,
                           'online_confirm_full': self.online_confirm_full,
                           'minimal_mode': self.minimal_mode},
                          f, indent=2, ensure_ascii=False)
            return True
        except Exception as e:
            print(f"保存设置失败: {e}")
            return False

    def get_db_path(self, pack_path: Path) -> Path:
        if not self._settings_file:
            return DEFAULT_DB_DIR / "unknown"
        base = self._settings_file.parent
        if self.storage_mode == "merged":
            return base
        return pack_path / "PulsesSwap_database"

# ==================== 日志系统 ====================
class LogManager:
    """日志缓冲 + 显示。

    显示分两档：
      · 单行模式（默认）：只显示「最近一条非细节日志」，避免回显类噪声刷屏；
      · 完整日志（日志页「显示完整日志」）：显示全部，含细节/进度条目。
    细节条目仍然会被记录，只是单行模式下不占用显示位。
    """

    # 这些层级默认算「细节日志」，只有完整日志模式才显示
    VERBOSE_LEVELS = ("DEBUG", "PROCESS")

    def __init__(self, text_widget, root):
        self.text_widget = text_widget
        self.root = root
        self.full_log = []          # [(log_line, level, verbose)]
        self.show_full = False
        self.widgets = []           # 同一份日志可以同时投到多个文本框
        self._configure_tags(text_widget)
        self.widgets.append(text_widget)

    @staticmethod
    def _configure_tags(widget):
        try:
            inner = widget._textbox
            inner.tag_configure('INFO', foreground=C_TEXT_MAIN)
            inner.tag_configure('WARNING', foreground=C_WARNING)
            inner.tag_configure('ERROR', foreground=C_ERROR)
            inner.tag_configure('SUCCESS', foreground=C_SUCCESS)
            inner.tag_configure('DEBUG', foreground=C_INFO)
            inner.tag_configure('PROCESS', foreground='#8E7BB8')
            inner.tag_configure('GUIDE', foreground=C_GUIDE_GLOW)
            inner.tag_configure('timestamp', foreground=C_TEXT_MUTED)
        except Exception:
            pass

    def attach(self, widget):
        """把同一份日志同时投到另一个文本框（主界面右下角的日志栏）。"""
        if widget is None or widget in self.widgets:
            return widget
        self._configure_tags(widget)
        self.widgets.append(widget)
        self._render(widget)
        return widget

    def log(self, message: str, level: str = 'INFO', verbose: bool = None):
        """verbose=None 时按层级判断；显式 True/False 可覆盖。"""
        if verbose is None:
            verbose = level in self.VERBOSE_LEVELS
        timestamp = datetime.now().strftime('%H:%M:%S')
        log_line = f"[{timestamp}] [{level}] {message}\n"
        self.full_log.append((log_line, level, bool(verbose)))
        # 完整日志长时间运行会无限长；保留最近 4000 行足够排障，
        # 也避免每次追加都把整块文本重绘一遍。
        if len(self.full_log) > 4000:
            del self.full_log[:1000]
        if threading.current_thread() is threading.main_thread():
            self._update_display()
        else:
            ui_call(self.root, self._update_display)

    def set_show_full(self, show_full: bool):
        self.show_full = show_full
        for widget in list(self.widgets):
            try:
                widget._log_seen = -1
            except Exception:
                pass
        if threading.current_thread() is threading.main_thread():
            self._update_display()
        else:
            ui_call(self.root, self._update_display)

    def _visible_entries(self):
        """当前该显示哪些行：完整模式全部，否则只留最近一条非细节日志。"""
        if self.show_full:
            return [(line, level) for line, level, _verbose in self.full_log]
        for log_line, level, verbose in reversed(self.full_log):
            if not verbose:
                return [(log_line, level)]
        return []

    def _update_display(self):
        for widget in list(self.widgets):
            self._render(widget)

    def _render(self, widget):
        try:
            if self.show_full:
                # 追加模式：完整日志只写新增的那一行，不再清空重绘。
                seen = int(getattr(widget, "_log_seen", -1))
                total = len(self.full_log)
                if seen > total:
                    seen = -1
                if seen == total:
                    return
                if seen >= 0 and seen == total - 1:
                    log_line, level, _verbose = self.full_log[-1]
                    self._insert_log(widget, log_line, level)
                    widget._log_seen = total
                    widget.see(END)
                    return
                widget.delete("1.0", END)
                for log_line, level, _verbose in self.full_log:
                    self._insert_log(widget, log_line, level)
                widget._log_seen = total
                widget.see(END)
                return
            widget.delete("1.0", END)
            for log_line, level in self._visible_entries():
                self._insert_log(widget, log_line, level)
            widget._log_seen = -1
            widget.see(END)
        except Exception:
            pass

    def _insert_log(self, widget, log_line: str, level: str):
        try:
            inner = widget._textbox
            end = log_line.find(']') + 1
            inner.insert(END, log_line[:end], 'timestamp')
            inner.insert(END, log_line[end:], level)
        except Exception:
            try:
                widget.insert(END, log_line)
            except Exception:
                pass

    def clear(self):
        self.full_log.clear()
        for widget in list(self.widgets):
            try:
                widget.delete("1.0", END)
                widget._log_seen = 0
            except Exception:
                pass

# ==================== 新手引导系统 ====================
class GuideManager:
    def __init__(self, root):
        self.root = root
        self._steps: dict = {}
        self._current: str | None = None
        self._originals: dict = {}

    def register(self, step_name: str, widgets: list = None,
                 desc: str = "", colors: tuple = None):
        """只登记步骤与说明文案。

        需求：去掉控件上的绿色描边高亮（Step 1 卡片那圈绿边），
        所以 widgets 不再参与显示 —— 引导只通过日志文案提示当前该做哪步。
        """
        self._steps[step_name] = {
            'widgets': [],
            'desc': desc,
            'colors': colors or (C_GUIDE_GLOW, BORDER_W_FOCUS),
        }

    def clear_registered(self):
        self._steps.clear()

    def show(self, step_name: str):
        self._restore_all()
        if step_name not in self._steps:
            self._current = None
            return
        self._current = step_name
        info = self._steps[step_name]
        border_color, border_width = info['colors']
        for w in info['widgets']:
            self._highlight(w, border_color, border_width)

    def hide(self):
        self._restore_all()
        self._current = None

    def _highlight(self, widget, color, width):
        try:
            wid = id(widget)
            if wid not in self._originals:
                try:
                    orig_bc = widget.cget('border_color')
                except Exception:
                    orig_bc = C_BORDER
                try:
                    orig_bw = widget.cget('border_width')
                except Exception:
                    orig_bw = BORDER_W
                self._originals[wid] = {
                    'widget': widget,
                    'border_color': orig_bc,
                    'border_width': orig_bw,
                }
            widget.configure(border_width=width)
            self._pulse(widget, color)
        except Exception:
            pass

    def _pulse(self, widget, color):
        """描边呼吸：在强调色与提亮色之间来回缓动（三角波），直到 hide()。"""
        light = lerp_color(color, "#FFFFFF", 0.6)

        def frame(e, raw):
            triangle = raw if raw <= 0.5 else (1.0 - raw)
            try:
                widget.configure(
                    border_color=lerp_color(color, light, triangle))
            except Exception:
                pass

        frame(0.0, 0.0)
        if config.ANIMATIONS_ENABLED:
            tween(widget, "guide", 1100, frame,
                  on_done=lambda: self._pulse(widget, color),
                  easing=ease_linear)

    def _restore_all(self):
        for wid, saved in list(self._originals.items()):
            try:
                w = saved['widget']
                cancel_tween(w, "guide")
                w.configure(border_color=saved['border_color'],
                            border_width=saved['border_width'])
            except Exception:
                pass
        self._originals.clear()

# ==================== 最近打开 ====================
class RecentPacksManager:
    def __init__(self, path: Path):
        self.path = path
        self.recent = []
        self.load()

    def load(self):
        if self.path.exists():
            try:
                with open(self.path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                self.recent = data.get('recent_packs', [])
            except Exception:
                self.recent = []

    def save(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            data = {}
            if self.path.exists():
                try:
                    with open(self.path, 'r', encoding='utf-8') as f:
                        data = json.load(f)
                except Exception:
                    data = {}
            data['recent_packs'] = self.recent
            with open(self.path, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
        except Exception:
            pass

    def add(self, pack_path: str, pack_name: str):
        self.recent = [r for r in self.recent if r.get('path') != pack_path]
        self.recent.insert(0, {
            'path': pack_path, 'name': pack_name,
            'last_opened': datetime.now().isoformat()})
        self.recent = self.recent[:10]
        self.save()

    def get_all(self) -> list[dict]:
        return self.recent

# ==================== TACZ 文件监控 ====================
class _TaczEventHandler(FileSystemEventHandler):
    IGNORE_NAMES = {'tacz-pre.toml', '.export-state.json', 'blacklist.txt'}
    IGNORE_DIRS = {'tacz_default_gun', 'tacz-default-gun'}

    def __init__(self, trigger):
        super().__init__()
        self.trigger = trigger

    def _interesting(self, path_str: str) -> bool:
        if not path_str:
            return False
        name = os.path.basename(path_str)
        if name in self.IGNORE_NAMES:
            return False
        if name.startswith('.') or name.endswith('.tmp') or name.endswith('~'):
            return False
        try:
            parts = Path(path_str).parts
            for d in self.IGNORE_DIRS:
                if d in parts:
                    return False
        except Exception:
            pass
        return True

    def on_any_event(self, event):
        try:
            if event.event_type == 'opened':
                return
            if not self._interesting(event.src_path):
                return
            dest = getattr(event, 'dest_path', None)
            if dest and not self._interesting(dest):
                return
            self.trigger()
        except Exception:
            pass


class TaczWatcher:
    DEBOUNCE_SEC = 0.45

    def __init__(self, tacz_path: Path, on_change_callback, log_manager=None,
                 extra_paths=None):
        self.tacz_path = tacz_path
        self.on_change_callback = on_change_callback
        self.log = log_manager
        self.extra_paths = [Path(p) for p in (extra_paths or []) if p]
        self.observer = None
        self._timer: threading.Timer | None = None
        self._lock = threading.Lock()
        self._active = False

    @property
    def is_active(self) -> bool:
        return self._active

    def start(self) -> bool:
        if not HAS_WATCHDOG or self._active:
            return False
        if not self.tacz_path or not self.tacz_path.exists():
            return False
        try:
            handler = _TaczEventHandler(self._schedule)
            self.observer = Observer()
            self.observer.daemon = True
            roots = [self.tacz_path] + list(self.extra_paths)
            seen = set()
            for root in roots:
                try:
                    key = str(Path(root).resolve()).lower()
                except Exception:
                    key = str(root).lower()
                if key in seen or not Path(root).exists():
                    continue
                seen.add(key)
                self.observer.schedule(handler, str(root), recursive=True)
            if not seen:
                return False
            self.observer.start()
            self._active = True
            if self.log:
                self.log.log(f"已启动 TACZ 监控: {self.tacz_path}", 'INFO',
                                  verbose=True)
            return True
        except Exception as e:
            if self.log:
                self.log.log(f"启动 TACZ 监控失败: {e}", 'WARNING')
            self.observer = None
            self._active = False
            return False

    def stop(self):
        with self._lock:
            if self._timer is not None:
                try:
                    self._timer.cancel()
                except Exception:
                    pass
                self._timer = None
        if self.observer is not None:
            try:
                self.observer.stop()
                self.observer.join(timeout=2)
            except Exception:
                pass
            self.observer = None
        if self._active and self.log:
            self.log.log("已停止 TACZ 监控", 'INFO', verbose=True)
        self._active = False

    def _schedule(self):
        with self._lock:
            if self._timer is not None:
                try:
                    self._timer.cancel()
                except Exception:
                    pass
            self._timer = threading.Timer(self.DEBOUNCE_SEC, self._fire)
            self._timer.daemon = True
            self._timer.start()

    def _fire(self):
        with self._lock:
            self._timer = None
        try:
            self.on_change_callback()
        except Exception as e:
            if self.log:
                self.log.log(f"文件变更回调出错: {e}", 'WARNING')

# ==================== 预设数据管理 ====================
PRESET_MARK_APPLIED = "✓ "


def preset_name_of(row_text: str) -> str:
    """列表行文本 → 预设名（「已应用」前缀不算名字）。"""
    if row_text.startswith(PRESET_MARK_APPLIED):
        return row_text[len(PRESET_MARK_APPLIED):]
    return row_text


_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL",
                   *(f"COM{i}" for i in range(1, 10)),
                   *(f"LPT{i}" for i in range(1, 10))}


def validate_preset_name(name: str) -> str:
    """预设名会直接当目录名用：必须是单层、非保留名、无非法字符。"""
    text = str(name or "").strip()
    if not text or text in (".", ".."):
        raise ValueError("预设名称不能为空")
    if len(text) > 80:
        raise ValueError("预设名称太长（最多 80 个字符）")
    for char in r'\/:*?"<>|':
        if char in text:
            raise ValueError(f"预设名称不能包含 {char}")
    if text.startswith("."):
        raise ValueError("预设名称不能以点开头")
    if text.endswith((" ", ".")):
        raise ValueError("预设名称不能以空格或点结尾")
    if text.split(".")[0].strip().upper() in _RESERVED_NAMES:
        raise ValueError(f"「{text}」是系统保留名，换一个")
    return text


def safe_preset_name(raw, fallback: str = "云端预设") -> str:
    """把云端 manifest 里的名字收拾成合法目录名（不合法就替换/兜底）。"""
    text = str(raw or "").strip()
    for char in r'\/:*?"<>|':
        text = text.replace(char, "_")
    text = text.strip(" .")[:80]
    if not text or text in (".", ".."):
        return fallback
    if text.split(".")[0].strip().upper() in _RESERVED_NAMES:
        return fallback
    return text


class PresetManager:
    PROTECTED_FILES = ['tacz-pre.toml', '.export-state.json', 'blacklist.txt']
    PROTECTED_DIRS = ['tacz_default_gun', 'tacz-default-gun']
    CACHE_FILE = '.cache.json'
    BATCH_SIZE = 5
    BATCH_DELAY = 0.005

    def __init__(self, db_path: Path, log_manager, tacz_path=None, pack_name=""):
        self.database_path = db_path
        self.tacz_path = tacz_path
        self.pack_name = pack_name
        self.log = log_manager
        self.current_preset: str | None = None
        self.presets: dict[str, dict] = {}
        self.cache_path = db_path / self.CACHE_FILE if db_path else None
        self.theme_state_path = db_path / ".theme_state.json" if db_path else None
        self.theme_state: dict = self._read_theme_state()

    def load_from_cache(self) -> bool:
        if not self.cache_path or not self.cache_path.exists():
            return False
        try:
            with open(self.cache_path, 'r', encoding='utf-8') as f:
                cache_data = json.load(f)
            db_mtime = self.database_path.stat().st_mtime if self.database_path.exists() else 0
            if cache_data.get('db_mtime', 0) != db_mtime:
                return False
            self.presets = cache_data.get('presets', {})
            self.current_preset = cache_data.get('current_preset')
            self.log.log(f"从缓存加载预设成功，共 {len(self.presets)} 个预设",
                          'SUCCESS', verbose=True)
            return True
        except Exception as e:
            self.log.log(f"加载缓存失败: {e}", 'WARNING')
            return False

    def save_cache(self):
        if not self.cache_path:
            return
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.cache_path, 'w', encoding='utf-8') as f:
                json.dump({
                    'db_mtime': self.database_path.stat().st_mtime if self.database_path.exists() else 0,
                    'presets': self.presets,
                    'current_preset': self.current_preset
                }, f, indent=2, ensure_ascii=False)
        except Exception as e:
            self.log.log(f"保存缓存失败: {e}", 'WARNING')

    def _normalize_applied(self) -> None:
        """一个库只能有一个「已应用」。多个说明索引被合并/拷贝坏了，全部重置。"""
        applied = [n for n, info in self.presets.items() if info.get('applied')]
        if len(applied) <= 1:
            return
        for name in applied:
            info = self.presets[name]
            info['applied'] = False
            try:
                self._update_preset_status(Path(info['path']), False)
            except Exception:
                pass
        self.current_preset = None
        self.log.log(
            f"检测到 {len(applied)} 个预设都标记为已应用，已全部重置；"
            f"请重新选择要应用的预设", 'WARNING')

    def _rebase_cached_paths(self):
        """缓存里可能是旧整合包版本的绝对路径；按当前数据库目录重新定位。"""
        changed = False
        for name, info in list(self.presets.items()):
            if not isinstance(info, dict):
                continue
            current = self.database_path / name
            stored_raw = str(info.get("path") or "")
            stored = Path(stored_raw) if stored_raw else None
            try:
                if stored is not None and not stored.is_absolute():
                    stored = self.database_path / stored
                same = (stored is not None and stored.exists()
                        and current.exists()
                        and stored.resolve() == current.resolve())
            except OSError:
                same = False
            if current.exists() and not same:
                info["path"] = str(current)
                changed = True
                self.log.log(
                    f"预设路径已迁移到当前数据库：{name} "
                    f"{stored_raw or '(空)'} -> {current}", "WARNING")
            elif not current.exists() and stored is not None and not stored.exists():
                self.log.log(f"预设目录不存在：{name}（缓存路径 {stored_raw}）",
                             "ERROR")
        if changed:
            self.save_cache()

    def load_all_presets(self, use_cache: bool = True):
        if use_cache and self.load_from_cache():
            self._rebase_cached_paths()
            self._normalize_applied()
            return
        self.presets = {}
        if not self.database_path.exists():
            return
        for preset_dir in self.database_path.iterdir():
            if preset_dir.is_dir() and not preset_dir.name.startswith('.'):
                self._load_preset(preset_dir)
        self._normalize_applied()
        self.log.log(f"预设加载完成，共 {len(self.presets)} 个预设", 'INFO',
                          verbose=True)
        self.save_cache()

    def _load_preset(self, preset_path: Path):
        try:
            index_file = preset_path / 'index.json'
            if not index_file.exists():
                self.presets[preset_path.name] = {
                    'path': str(preset_path), 'name': preset_path.name,
                    'version': 'v1.0.0', 'gunpacks': {}, 'applied': False,
                    'incremental_count': 0,
                    'group': False, 'theme_count': 0, 'theme_error': ''}
                return
            with open(index_file, 'r', encoding='utf-8') as f:
                data = json.load(f)

            raw = data.get('gunpacks', {})
            standard = {}
            for name, value in raw.items():
                if isinstance(value, dict):
                    standard[name] = value
                elif isinstance(value, (list, tuple)):
                    standard[name] = {'type': 'zip', 'size': 0,
                                      'file_count': 1,
                                      'legacy_hash': str(value[0]) if value else ''}
                else:
                    standard[name] = {'type': 'zip', 'size': 0, 'file_count': 1}
            if standard != raw:
                data['gunpacks'] = standard
                with open(index_file, 'w', encoding='utf-8') as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)
                self.log.log(f"预设 '{preset_path.name}' 已自动适配为新格式", 'INFO',
                          verbose=True)

            version = (data.get('version')
                       or data.get('description')
                       or 'v1.0.0')
            group_info = self._read_theme_summary(preset_path, standard)
            self.presets[preset_path.name] = {
                'path': str(preset_path),
                'name': data.get('name', preset_path.name),
                'version': version,
                'gunpacks': standard,
                'applied': data.get('applied', False),
                'incremental_count': data.get('incremental_count', 0),
                **group_info}
            if self.presets[preset_path.name]['applied']:
                self.current_preset = preset_path.name
        except Exception as e:
            self.log.log(f"加载预设 {preset_path.name} 失败: {e}", 'ERROR')

    # ------------------------------------------------------------------
    # 预设组 / 主题包
    # ------------------------------------------------------------------
    def _read_theme_summary(self, preset_path: Path, gunpacks: dict) -> dict:
        file_path = preset_path / themes_mod.FILENAME
        if not file_path.exists():
            return {'group': False, 'theme_count': 0,
                    'theme_revision': 0, 'theme_error': ''}
        try:
            data = themes_mod.load(file_path, preset=preset_path.name,
                                   gunpacks=gunpacks)
            return {'group': True,
                    'theme_count': len(data.get('themes') or []),
                    'theme_revision': int(data.get('revision') or 0),
                    'theme_error': ''}
        except Exception as exc:                    # noqa: BLE001
            self.log.log(f"主题包索引不可用「{preset_path.name}」：{exc}",
                         'WARNING')
            return {'group': True, 'theme_count': 0,
                    'theme_revision': 0, 'theme_error': str(exc)}

    def _read_theme_state(self) -> dict:
        path = self.theme_state_path
        if path is None or not path.is_file():
            return {'schema': 1, 'presets': {}}
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(data, dict) or not isinstance(
                    data.get('presets'), dict):
                raise ValueError("格式不对")
            return {'schema': 1, 'presets': data.get('presets') or {}}
        except Exception as exc:                    # noqa: BLE001
            self.log.log(f"读取主题选择状态失败：{exc}", 'WARNING')
            return {'schema': 1, 'presets': {}}

    def _write_theme_state(self) -> None:
        path = self.theme_state_path
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temp = path.with_name(path.name + ".tmp")
            with open(temp, 'w', encoding='utf-8') as handle:
                json.dump(self.theme_state, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, path)
        except Exception as exc:                    # noqa: BLE001
            self.log.log(f"保存主题选择状态失败：{exc}", 'WARNING')

    def is_group(self, name: str) -> bool:
        info = self.presets.get(name) or {}
        return bool(info.get('group')) and bool(
            (Path(info.get('path', '')) / themes_mod.FILENAME).is_file())

    def theme_index(self, name: str) -> dict | None:
        info = self.presets.get(name)
        if not info:
            return None
        file_path = Path(info['path']) / themes_mod.FILENAME
        if not file_path.is_file():
            return None
        return themes_mod.load(file_path, preset=name,
                               gunpacks=info.get('gunpacks') or {})

    def theme_state_of(self, name: str) -> dict:
        info = self.presets.get(name) or {}
        state = (self.theme_state.get('presets') or {}).get(name)
        if not isinstance(state, dict):
            state = {}
        if not state and info.get('applied'):
            state = self._infer_theme_state(name)
            if state:
                self._set_theme_state(name, state.get('themes') or [],
                                      full=state.get('mode') == 'full')
        return dict(state)

    def _infer_theme_state(self, name: str) -> dict:
        info = self.presets.get(name) or {}
        if not info.get('applied') or not self.tacz_path:
            return {}
        actual = set(self._get_gunpacks_from_folder(Path(self.tacz_path)))
        if not self.is_group(name):
            # 降级后的普通预设仍可能只是当前 tacz 子集；界面不能谎称完整。
            all_names = set((info.get('gunpacks') or {}).keys())
            mode = 'full' if actual == all_names else 'custom'
            return {'mode': mode, 'themes': [], 'inferred': True}
        try:
            data = self.theme_index(name)
        except Exception:
            data = None
        if data:
            all_names = set((info.get('gunpacks') or {}).keys())
            if actual == all_names:
                return {'mode': 'full', 'themes': [], 'inferred': True}
            for theme in data.get('themes') or []:
                if set(theme.get('gunpacks') or []) == actual:
                    return {'mode': 'themes', 'themes': [theme['id']],
                            'inferred': True}
            every = set(themes_mod.union_gunpacks(data, None))
            if actual == every:
                return {'mode': 'themes',
                        'themes': [item['id'] for item in data.get('themes') or []],
                        'inferred': True}
        return {'mode': 'custom', 'themes': [], 'inferred': True}

    def _set_theme_state(self, name: str, theme_ids: list[str],
                         full: bool = False) -> None:
        presets = self.theme_state.setdefault('presets', {})
        if not self.is_group(name):
            presets.pop(name, None)
        elif full:
            presets[name] = {'mode': 'full', 'themes': [],
                             'updated_at': int(time.time())}
        else:
            presets[name] = {'mode': 'themes',
                             'themes': [str(item) for item in theme_ids],
                             'updated_at': int(time.time())}
        self._write_theme_state()

    def theme_details(self, name: str) -> dict:
        info = self.presets.get(name)
        if not info:
            raise ValueError("预设不存在")
        if not self.is_group(name):
            return {'group': False, 'themes': [], 'stats': {},
                    'state': {}, 'outdated': False, 'gunpacks': []}
        data = self.theme_index(name)
        stats = themes_mod.stats(data, info.get('gunpacks') or {})
        state = self.theme_state_of(name)
        memberships: dict[str, list[str]] = {}
        for theme in data.get('themes') or []:
            for pack in theme.get('gunpacks') or []:
                memberships.setdefault(pack, []).append(theme.get('name') or '')
        gunpacks = []
        for pack in (info.get('gunpacks') or {}):
            owners = memberships.get(pack, [])
            fingerprint = (info.get('gunpacks') or {}).get(pack) or {}
            gunpacks.append({'name': pack, 'themes': owners,
                             'assigned': bool(owners),
                             'shared': len(owners) > 1,
                             'size': int(fingerprint.get('size') or 0)})
        outdated = False
        if info.get('applied') and self.tacz_path:
            actual = set(self._get_gunpacks_from_folder(Path(self.tacz_path)))
            if state.get('mode') == 'full':
                expected = set((info.get('gunpacks') or {}).keys())
            elif state.get('mode') == 'themes':
                try:
                    expected = set(themes_mod.union_gunpacks(
                        data, state.get('themes') or []))
                except themes_mod.ThemeError:
                    expected = set()
            else:
                expected = actual
            outdated = bool(expected) and actual != expected
        return {
            'group': True,
            'themes': data.get('themes') or [],
            'stats': stats,
            'state': state,
            'outdated': outdated,
            'gunpacks': gunpacks,
            'revision': int(data.get('revision') or 0),
        }

    def upgrade_group(self, name: str) -> dict:
        info = self.presets.get(name)
        if not info:
            raise ValueError("预设不存在")
        if self.is_group(name):
            raise ValueError("这个预设已经是预设组")
        if not info.get('gunpacks'):
            self.update_preset_index(name)
            info = self.presets.get(name) or {}
        gunpacks = list((info.get('gunpacks') or {}).keys())
        if not gunpacks:
            raise ValueError("这个预设还没有枪包，不能拆分主题包")
        data = themes_mod.empty(name)
        data['themes'] = [themes_mod.create_theme("全部枪包", gunpacks,
                                                  "升级时自动创建，可直接完整加载")]
        saved = themes_mod.save(Path(info['path']) / themes_mod.FILENAME,
                                data, preset=name, gunpacks=info['gunpacks'])
        info.update({'group': True, 'theme_count': len(saved['themes']),
                     'theme_revision': saved['revision'], 'theme_error': ''})
        self.save_cache()
        self.log.log(f"预设「{name}」已升级为预设组，默认主题「全部枪包」",
                     'SUCCESS')
        return self.theme_details(name)

    def downgrade_group(self, name: str) -> dict:
        info = self.presets.get(name)
        if not info:
            raise ValueError("预设不存在")
        if not self.is_group(name):
            raise ValueError("这个预设不是预设组")
        file_path = Path(info['path']) / themes_mod.FILENAME
        themes_mod.backup(file_path)
        try:
            file_path.unlink()
        except OSError as exc:
            raise RuntimeError(f"删除主题包索引失败：{exc}")
        states = self.theme_state.setdefault('presets', {})
        if info.get('applied'):
            states[name] = {'mode': 'custom', 'themes': [],
                            'updated_at': int(time.time())}
        else:
            states.pop(name, None)
        self._write_theme_state()
        # 降级只删主题划分，不能把父索引交给“只扫 tacz”的逻辑：
        # 部分加载时未选枪包还在预设目录，直接重扫会缩水成子集。
        if info.get('applied') and self.tacz_path:
            merged = self._get_gunpacks_from_folder(Path(info['path']))
            merged.update(self._get_gunpacks_from_folder(Path(self.tacz_path)))
            if merged:
                info['gunpacks'] = merged
                index_file = Path(info['path']) / 'index.json'
                try:
                    data = json.loads(index_file.read_text(encoding='utf-8'))
                except (OSError, ValueError):
                    data = {}
                data['gunpacks'] = merged
                data['name'] = info.get('name', name)
                data['applied'] = True
                data.setdefault('version', info.get('version', 'v1.0.0'))
                try:
                    index_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
                except OSError as exc:
                    self.log.log(f"降级后保存父索引失败：{exc}", 'ERROR')
        info.update({'group': False, 'theme_count': 0,
                     'theme_revision': 0, 'theme_error': ''})
        self.save_cache()
        self.log.log(
            f"预设「{name}」已改回普通预设；tacz 与父索引保持完整", 'SUCCESS')
        return self.theme_details(name)

    def save_themes(self, name: str, items: list[dict],
                   expected_revision: int | None = None) -> dict:
        info = self.presets.get(name)
        if not info:
            raise ValueError("预设不存在")
        if not self.is_group(name):
            raise ValueError("这个预设不是预设组")
        if not isinstance(items, list):
            raise themes_mod.ThemeError("主题包列表格式不对")
        if not items:
            raise themes_mod.ThemeError(
                "至少保留一个主题包；不想用主题包请点「改回普通预设」")
        existing_index = self.theme_index(name)
        if (expected_revision is not None
                and int(existing_index.get('revision') or 0) != int(expected_revision)):
            raise themes_mod.ThemeError(
                "主题包已被其他操作更新，请关闭管理器后重新打开再修改")
        current = themes_mod.by_id(existing_index)
        prepared: list[dict] = []
        for index, raw in enumerate(items):
            if not isinstance(raw, dict):
                raise themes_mod.ThemeError("主题包条目格式不对")
            raw_id = str(raw.get('id') or '').strip().lower()
            if raw_id:
                if raw_id not in current:
                    raise themes_mod.ThemeError(
                        "主题包列表已经变化，请关闭后重新打开管理器")
                created_at = current[raw_id].get('created_at') or themes_mod.now_iso()
            else:
                raw_id = themes_mod._new_id(
                    [item.get('id') for item in prepared])
                created_at = themes_mod.now_iso()
            old = current.get(raw_id) or {}
            packs = raw.get('gunpacks')
            if not isinstance(packs, (list, tuple)):
                raise themes_mod.ThemeError(
                    f"主题包「{raw.get('name') or index + 1}」的枪包列表格式不对")
            same = (old.get('name') == str(raw.get('name') or '').strip()
                    and old.get('description') == str(raw.get('description') or '').strip()
                    and list(old.get('gunpacks') or []) == [str(p).strip() for p in packs])
            prepared.append({
                'id': raw_id,
                'name': str(raw.get('name') or '').strip(),
                'description': str(raw.get('description') or '').strip(),
                'gunpacks': [str(p).strip() for p in packs if str(p).strip()],
                'created_at': created_at,
                'updated_at': (old.get('updated_at') if same and old
                               else themes_mod.now_iso()),
            })
        new_ids = {item['id'] for item in prepared}
        state = self.theme_state_of(name)
        if (info.get('applied') and state.get('mode') == 'themes'
                and set(state.get('themes') or []) - new_ids):
            raise themes_mod.ThemeError(
                "正在使用的主题包不能删除；请先应用其他主题包，或把预设收回")
        data = dict(self.theme_index(name))
        data['themes'] = prepared
        data['preset'] = name
        saved = themes_mod.save(Path(info['path']) / themes_mod.FILENAME,
                                data, preset=name, gunpacks=info['gunpacks'])
        info.update({'group': True, 'theme_count': len(saved['themes']),
                     'theme_revision': saved['revision'], 'theme_error': ''})
        self.save_cache()
        self.log.log(f"预设「{name}」主题包已保存：{len(saved['themes'])} 个",
                     'SUCCESS')
        return self.theme_details(name)

    def reload_preset(self, name: str) -> bool:
        """在线同步改了磁盘内容后，把单个预设从 index.json 重新读一遍。"""
        info = self.presets.get(name)
        if not info:
            return False
        path = Path(info['path'])
        if not path.exists():
            return False
        self._load_preset(path)
        self.save_cache()
        return True

    def create_preset(self, name: str, version: str = 'v1.0.0') -> bool:
        if name in self.presets:
            return False
        try:
            name = validate_preset_name(name)
        except ValueError as exc:
            self.log.log(f"预设名不合法：{exc}", 'ERROR')
            return False
        preset_path = self.database_path / name
        try:
            preset_path.mkdir(parents=True, exist_ok=True)
            index_data = {'name': name, 'version': version, 'gunpacks': {},
                          'applied': False, 'incremental_count': 0}
            with open(preset_path / 'index.json', 'w', encoding='utf-8') as f:
                json.dump(index_data, f, indent=2, ensure_ascii=False)
            with open(preset_path / 'version.txt', 'w', encoding='utf-8') as f:
                f.write(version)
            self.presets[name] = {
                'path': str(preset_path), 'name': name, 'version': version,
                'gunpacks': {}, 'applied': False, 'incremental_count': 0,
                'group': False, 'theme_count': 0, 'theme_error': ''}
            self.save_cache()
            self.log.log(f"预设 '{name}' 创建成功", 'SUCCESS')
            return True
        except Exception as e:
            self.log.log(f"创建预设失败: {e}", 'ERROR')
            return False

    def update_preset_version(self, preset_name: str, version: str) -> bool:
        if preset_name not in self.presets:
            return False
        try:
            preset_info = self.presets[preset_name]
            preset_info['version'] = version
            preset_path = Path(preset_info['path'])
            index_file = preset_path / 'index.json'
            if index_file.exists():
                with open(index_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                data['version'] = version
                with open(index_file, 'w', encoding='utf-8') as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)
            with open(preset_path / 'version.txt', 'w', encoding='utf-8') as f:
                f.write(version)
            self.save_cache()
            return True
        except Exception as e:
            self.log.log(f"更新版本号失败: {e}", 'ERROR')
            return False

    def rename_preset(self, old_name: str, new_name: str) -> bool:
        if old_name not in self.presets:
            return False
        try:
            new_name = validate_preset_name(new_name)
        except ValueError as exc:
            self.log.log(f"预设名不合法：{exc}", 'ERROR')
            return False
        if new_name == old_name:
            return True
        if new_name in self.presets:
            return False
        preset_info = self.presets[old_name]
        old_path = Path(preset_info['path'])
        new_path = self.database_path / new_name
        renamed = False
        try:
            if new_path.exists():
                raise FileExistsError(f"目标目录已存在：{new_path.name}")
            # 先只改目录；applied/current 在最后一步才动，失败就不用回滚状态
            old_path.rename(new_path)
            renamed = True
            index_file = new_path / 'index.json'
            if index_file.exists():
                with open(index_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                data['name'] = new_name
                with open(index_file, 'w', encoding='utf-8') as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)
            theme_file = new_path / themes_mod.FILENAME
            if theme_file.is_file():
                try:
                    theme_data = themes_mod.load(
                        theme_file, gunpacks=preset_info.get('gunpacks') or {})
                    themes_mod.save(
                        theme_file, theme_data, preset=new_name,
                        gunpacks=preset_info.get('gunpacks') or {},
                        bump_revision=False)
                except Exception as exc:            # noqa: BLE001
                    self.log.log(
                        f"重命名后更新主题索引失败：{exc}", 'WARNING')
            theme_states = self.theme_state.setdefault('presets', {})
            if old_name in theme_states:
                theme_states[new_name] = theme_states.pop(old_name)
                self._write_theme_state()
            preset_info['path'] = str(new_path)
            preset_info['name'] = new_name
            self.presets[new_name] = preset_info
            self.presets.pop(old_name, None)
            if preset_info.get('applied'):
                self.current_preset = new_name
                self._update_preset_status(new_path, True)
            self.save_cache()
            return True
        except Exception as e:
            self.log.log(f"重命名预设失败: {e}", 'ERROR')
            if renamed:
                try:
                    new_path.rename(old_path)
                except OSError as exc:
                    self.log.log(f"改名回滚失败，目录可能停在 {new_path}: {exc}", 'ERROR')
            return False

    def delete_preset(self, name: str) -> bool:
        if name not in self.presets:
            return False
        if self.presets[name].get('applied', False):
            self.log.log(f"预设 '{name}' 已应用，请先取消应用再删除", 'WARNING')
            return False
        try:
            preset_info = self.presets[name]
            preset_path = Path(preset_info['path'])
            if preset_path.exists():
                shutil.rmtree(preset_path)
            del self.presets[name]
            if self.current_preset == name:
                self.current_preset = None
            self.save_cache()
            return True
        except Exception as e:
            self.log.log(f"删除预设失败: {e}", 'ERROR')
            return False

    def _get_gunpacks_from_folder(self, folder_path: Path) -> dict:
        result = {}
        if not folder_path.exists():
            return result
        protected_all = self.PROTECTED_FILES + self.PROTECTED_DIRS
        for item in folder_path.iterdir():
            if (item.name in ['description.txt', 'index.json', 'version.txt']
                    or themes_mod.is_metadata_name(item.name)):
                continue
            if item.name in protected_all:
                continue
            fp = get_item_fingerprint(item)
            if fp:
                result[item.name] = fp
        return result

    def detect_changes(self, preset_name: str) -> dict:
        preset_info = self.presets.get(preset_name)
        if not preset_info or not self.tacz_path:
            return {'added': [], 'removed': [], 'modified': []}
        current = self._get_gunpacks_from_folder(self.tacz_path)
        if self._uses_merged_roots(preset_name):
            merged = self._get_gunpacks_from_folder(Path(preset_info['path']))
            merged.update(current)
            current = merged
        indexed = preset_info.get('gunpacks', {})
        added, removed, modified = [], [], []
        for name, curr_fp in current.items():
            if name not in indexed:
                added.append(name)
            elif not fingerprints_match(curr_fp, indexed[name]):
                modified.append(name)
        for name in indexed:
            if name not in current:
                removed.append(name)
        return {'added': added, 'removed': removed, 'modified': modified}

    def has_changes(self, preset_name: str) -> bool:
        c = self.detect_changes(preset_name)
        return bool(c['added'] or c['removed'] or c['modified'])

    def _move_items(self, src_dir: Path, dst_dir: Path, exclude=None,
                    progress_callback=None, only: set[str] | None = None) -> list[str]:
        """把 src_dir 的条目移到 dst_dir；遇到第一个失败就停下，返回已移动的名字。

        失败后继续搬只会让「半成品」更大，调用方也没法回滚。返回值用于
        出错时把已经搬过去的东西搬回来。

        ``only`` 用于预设组部分加载：只移动选中的枪包，未选中的留在父预设目录。
        """
        if not src_dir.exists():
            return []
        exclude = exclude or []
        items = [i for i in src_dir.iterdir()
                 if i.name not in exclude
                 and not (i.is_file() and themes_mod.is_metadata_name(i.name))
                 and (only is None or i.name in only)]
        total = len(items)
        moved: list[str] = []
        for i, item in enumerate(items):
            try:
                dest = dst_dir / item.name
                if dest.exists():
                    if dest.is_dir():
                        shutil.rmtree(dest)
                    else:
                        dest.unlink()
                shutil.move(str(item), str(dest))
                moved.append(item.name)
                if progress_callback:
                    progress_callback(i + 1, total, f"移动 {item.name}")
                if (i + 1) % self.BATCH_SIZE == 0:
                    time.sleep(self.BATCH_DELAY)
            except Exception as e:
                self.log.log(f"移动 {item.name} 失败: {e}", 'WARNING')
                break
        return moved

    def _clear_dir(self, dir_path: Path, exclude=None):
        if not dir_path.exists():
            return
        exclude = exclude or []
        for item in dir_path.iterdir():
            if item.name in exclude:
                continue
            try:
                if item.is_dir():
                    shutil.rmtree(item)
                else:
                    item.unlink()
            except Exception as e:
                self.log.log(f"删除 {item.name} 失败: {e}", 'ERROR')

    def _safe_remove(self, path: Path) -> bool:
        if move_to_recycle_bin(path):
            return True
        try:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
            return True
        except Exception as e:
            self.log.log(f"删除 {path.name} 失败: {e}", 'ERROR')
            return False

    def detach_preset(self, preset_name: str, progress_callback=None) -> bool:
        """把当前已应用的预设从 tacz 收回预设目录，供“同步后再替换”使用。

        只在 preset_name 确实是当前 applied 时动作；调用方负责在失败时恢复。
        """
        if preset_name not in self.presets:
            return False
        info = self.presets[preset_name]
        if not info.get("applied"):
            return True
        if not self.tacz_path or not self.tacz_path.exists():
            return False
        target = Path(info["path"])
        tacz = Path(self.tacz_path)
        target.mkdir(parents=True, exist_ok=True)
        protected = self.PROTECTED_FILES + self.PROTECTED_DIRS
        moved = self._move_items(tacz, target, protected, progress_callback)
        leftovers = [p.name for p in tacz.iterdir()
                     if p.name not in protected]
        if leftovers:
            # 把已经搬走的还回去，绝不留下“tacz 空了但标记已应用”的状态
            self._move_items(target, tacz, list(("description.txt", "index.json",
                                                "version.txt")) + list(protected),
                             only=set(moved))
            self.log.log(f"收回预设失败，仍有 {len(leftovers)} 项留在 tacz",
                         "ERROR")
            return False
        info["applied"] = False
        self._update_preset_status(target, False, strict=True)
        self.current_preset = None
        self.save_cache()
        self.log.log(f"已把预设 '{preset_name}' 从 tacz 收回，准备更新",
                     "INFO", verbose=True)
        return True

    def apply_preset(self, preset_name: str, progress_callback=None,
                     selection: set[str] | None = None,
                     theme_ids: list[str] | None = None,
                     full: bool = False) -> bool:
        if preset_name not in self.presets:
            return False
        if not self.tacz_path or not self.tacz_path.exists():
            return False
        current_applied = None
        for name, info in self.presets.items():
            if info.get('applied', False):
                current_applied = name
                break
        # 同一个预设重新应用（例如换一组主题包）必须继续走回收/重装，
        # 不能因为 applied 已经是它就提前返回。
        if current_applied == preset_name and selection is None and not full:
            return True

        target_preset = self.presets[preset_name]
        target_path = Path(target_preset['path'])
        protected_all = self.PROTECTED_FILES + self.PROTECTED_DIRS
        metadata = ('description.txt', 'index.json', 'version.txt',
                    themes_mod.FILENAME)
        tacz = Path(self.tacz_path)
        selected = set(selection) if selection is not None else None
        if selected is not None:
            if not selected:
                self.log.log("没有选择任何主题包，已取消应用", 'WARNING')
                return False
            available = {item.name for item in target_path.iterdir()
                         if item.name not in metadata
                         and item.name not in protected_all}
            if current_applied == preset_name:
                # 同一预设换主题包时，已加载的文件当前在 tacz 里。
                available |= {item.name for item in tacz.iterdir()
                              if item.name not in protected_all}
            missing = sorted(selected - available)
            if missing:
                self.log.log(
                    f"主题包引用的枪包不存在：{missing[:6]}", 'ERROR')
                return False
        cur_info = self.presets.get(current_applied) if current_applied else None
        cur_path = Path(cur_info['path']) if cur_info else None
        phase = "preflight"
        moved_target: list[str] = []

        def _leftover(extra=()):
            return [p.name for p in tacz.iterdir()
                    if p.name not in protected_all and p.name not in extra]

        try:
            self.log.log(f"开始切换预设: {current_applied or 'None'} -> {preset_name}", 'PROCESS')
            # 预检：tacz 必须可写。只读目录下如果直接搬，会出现「删不掉旧文件、
            # 新枪包却移进去、最后还标记成已应用」的半成品状态。
            probe = tacz / ".pulses_write_probe"
            try:
                probe.write_bytes(b"x")
                probe.unlink()
            except OSError as exc:
                self.log.log(f"tacz 目录不可写，无法替换：{exc}", 'ERROR')
                return False

            # 没有任何 applied 标记但 tacz 里有东西：先收进一个“恢复”预设，
            # 绝不能直接清空 —— 合并库/索引损坏/崩溃后这里会有用户真实枪包。
            if cur_info is None:
                stray = _leftover(())
                if stray:
                    phase = "rescue"
                    rescue_name = "恢复的枪包 " + time.strftime("%Y%m%d-%H%M%S")
                    n = 1
                    while rescue_name in self.presets:
                        n += 1
                        rescue_name = (f"恢复的枪包 {time.strftime('%Y%m%d-%H%M%S')}"
                                       f"-{n}")
                    if not self.create_preset(rescue_name, "v1.0.0"):
                        raise OSError("tacz 里有未归属的枪包，且无法创建恢复预设")
                    rescue = self.presets[rescue_name]
                    rescue_path = Path(rescue['path'])
                    moved = self._move_items(tacz, rescue_path, protected_all,
                                             progress_callback)
                    stuck = _leftover(())
                    if stuck:
                        raise OSError(
                            f"tacz 里有 {len(stuck)} 个文件收不进恢复预设：{stuck[:3]}")
                    self.log.log(
                        f"tacz 里有 {len(moved)} 个未归属枪包，"
                        f"已收进预设「{rescue_name}」", 'WARNING')
                    cur_info = None
                    cur_path = None

            phase = "reclaim"
            if cur_info is not None:
                moved = self._move_items(tacz, cur_path, protected_all,
                                         progress_callback)
                stuck = _leftover(())
                if stuck:
                    # 没搬干净就不能往下清空 —— 否则这些文件会被当垃圾删掉
                    raise OSError(f"有 {len(stuck)} 个文件无法回收：{stuck[:3]}")
                cur_info['applied'] = False
                self._update_preset_status(cur_path, False)
                self.log.log(f"已回收 {len(moved)} 个枪包到 '{current_applied}'",
                             'INFO', verbose=True)

            phase = "clear"
            self._clear_dir(tacz, protected_all)
            leftovers = _leftover(())
            if leftovers:
                raise OSError(f"tacz 没有被清空（{len(leftovers)} 项删不掉）：{leftovers[:3]}")

            phase = "load"
            moved_target = self._move_items(target_path, tacz, list(metadata),
                                            progress_callback, only=selected)
            if not isinstance(moved_target, (list, tuple)):
                moved_target = []
            if selected is not None:
                missing = sorted(name for name in selected
                                 if not (tacz / name).exists())
                if missing:
                    raise OSError(
                        f"{len(missing)} 个主题包枪包没能移入 tacz：{missing[:3]}")
            else:
                remaining = [p.name for p in target_path.iterdir()
                             if p.name not in metadata
                             and not themes_mod.is_metadata_name(p.name)]
                if remaining:
                    raise OSError(
                        f"{len(remaining)} 个枪包没能移入 tacz：{remaining[:3]}")

            phase = "done"
            target_preset['applied'] = True
            self._update_preset_status(target_path, True, strict=True)
            self.current_preset = preset_name
            self._set_theme_state(
                preset_name,
                theme_ids if selected is not None else [],
                full=bool(full or selected is None))
            self.save_cache()
            detail = (f"，主题包 {len(theme_ids or [])} 个" if selected is not None
                      else "，完整加载")
            self.log.log(
                f"成功应用预设 '{preset_name}' (移动了 {len(moved_target)} 个枪包{detail})",
                'SUCCESS')
            return True
        except Exception as e:
            self.log.log(f"应用预设失败: {e}", 'ERROR')
            try:
                if phase == "reclaim":
                    # 回收阶段就失败了：原预设的文件还在 tacz / 已回收一部分。
                    # 保持「已应用」，下次重试会先再回收，绝不会被 _clear_dir 删掉。
                    if cur_info is not None:
                        cur_info['applied'] = True
                        self._update_preset_status(cur_path, True)
                        self.current_preset = current_applied
                    target_preset['applied'] = False
                    self._update_preset_status(target_path, False)
                elif phase == "clear":
                    # 回收成功、清空失败：尽量把残留还给原预设；还不掉就保持
                    # 原预设 applied，避免它在下次替换时被当成垃圾清掉。
                    still = _leftover(())
                    if cur_info is not None and cur_path is not None:
                        for name in list(still):
                            src, dst = tacz / name, cur_path / name
                            if src.exists() and not dst.exists():
                                try:
                                    shutil.move(str(src), str(dst))
                                except OSError as exc:
                                    self.log.log(f"回滚 {name} 失败: {exc}", 'WARNING')
                        still = _leftover(())
                        cur_info['applied'] = bool(still)
                        self._update_preset_status(cur_path, bool(still))
                        self.current_preset = current_applied if still else None
                    target_preset['applied'] = False
                    self._update_preset_status(target_path, False)
                else:
                    # 已经在往 tacz 搬新预设：把搬过去的搬回预设目录
                    for name in moved_target:
                        src, dst = tacz / name, target_path / name
                        if not src.exists():
                            continue
                        try:
                            if dst.exists():
                                if dst.is_dir():
                                    shutil.rmtree(dst)
                                else:
                                    dst.unlink()
                            shutil.move(str(src), str(dst))
                        except OSError as exc:
                            self.log.log(f"回滚 {name} 失败: {exc}", 'WARNING')
                    leftover = _leftover(())
                    if leftover:
                        self.log.log(
                            f"tacz 里仍残留 {leftover[:3]}，请手动检查后再替换", 'ERROR')
                    target_preset['applied'] = False
                    self._update_preset_status(target_path, False)
                    if cur_info is not None:
                        cur_info['applied'] = False
                        self._update_preset_status(cur_path, False)
                    self.current_preset = None
                self.save_cache()
            except Exception:
                pass
            return False

    def _update_preset_status(self, preset_path: Path, applied: bool,
                              strict: bool = False) -> bool:
        try:
            index_file = preset_path / 'index.json'
            if not index_file.exists():
                return True
            with open(index_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
            data['applied'] = applied
            temp = index_file.with_name(index_file.name + '.tmp')
            with open(temp, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp, index_file)
            for name, info in self.presets.items():
                if Path(info['path']) == preset_path:
                    info['applied'] = applied
                    break
            self.save_cache()
            return True
        except Exception as e:
            self.log.log(f"更新预设状态失败: {e}", 'ERROR')
            if strict:
                raise OSError(f"预设状态写盘失败：{e}") from e
            return False

    def _uses_merged_roots(self, preset_name: str) -> bool:
        """部分加载（含降级后保留的自定义子集）必须合并父目录与 tacz。"""
        return self.is_group(preset_name) or (
            self.theme_state_of(preset_name).get('mode') == 'custom')

    def update_preset_index(self, preset_name: str, from_tacz: bool = False) -> bool:
        if preset_name not in self.presets:
            return False
        preset_info = self.presets[preset_name]
        preset_path = Path(preset_info['path'])
        try:
            if from_tacz and self.tacz_path:
                gunpacks = self._get_gunpacks_from_folder(self.tacz_path)
                if self._uses_merged_roots(preset_name):
                    # 部分加载时，未选中的枪包还留在父预设目录；只扫 tacz
                    # 会把父索引缩水成子集，造成下一次应用丢枪包。
                    tacz_count = len(gunpacks)
                    merged = self._get_gunpacks_from_folder(preset_path)
                    merged.update(gunpacks)
                    gunpacks = merged
                    self.log.log(
                        f"预设组索引合并：tacz {tacz_count} 个 + 预设目录，"
                        f"共 {len(gunpacks)} 个", 'INFO', verbose=True)
                else:
                    self.log.log(f"从Tacz读取到 {len(gunpacks)} 个枪包", 'INFO',
                              verbose=True)
            else:
                gunpacks = self._get_gunpacks_from_folder(preset_path)
                self.log.log(f"从预设 '{preset_name}' 读取到 {len(gunpacks)} 个枪包",
                          'INFO', verbose=True)
            index_data = {
                'name': preset_info['name'],
                'version': preset_info.get('version', 'v1.0.0'),
                'gunpacks': gunpacks,
                'applied': preset_info.get('applied', False),
                'incremental_count': preset_info.get('incremental_count', 0)}
            with open(preset_path / 'index.json', 'w', encoding='utf-8') as f:
                json.dump(index_data, f, indent=2, ensure_ascii=False)
            preset_info['gunpacks'] = gunpacks
            self.save_cache()
            self.log.log(f"预设 '{preset_name}' 校验数据已更新", 'SUCCESS')
            return True
        except Exception as e:
            self.log.log(f"更新预设索引失败: {e}", 'ERROR')
            return False

    def get_current_gunpacks_for_preset(self, preset_name: str, use_cache: bool = True) -> dict:
        if preset_name not in self.presets:
            return {}
        preset_info = self.presets[preset_name]
        if self.is_group(preset_name):
            # 预设组始终展示父预设全量清单；部分加载只影响 tacz 里实际有
            # 哪些文件，不能把 UI 的枪包列表变成子集。
            if preset_info.get('gunpacks'):
                return preset_info['gunpacks']
            return self._get_gunpacks_from_folder(Path(preset_info['path']))
        if preset_info.get('applied', False):
            if self.tacz_path and self.tacz_path.exists():
                return self._get_gunpacks_from_folder(self.tacz_path)
            return {}
        if use_cache and preset_info.get('gunpacks'):
            return preset_info['gunpacks']
        return self._get_gunpacks_from_folder(Path(preset_info['path']))
