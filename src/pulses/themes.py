"""主题包索引（预设组）。

设计约束（见 docs/3.4-product-analysis.md）：

* 不改变预设目录既有结构；主题只写一个 ``_pulses_themes.json``。
* 一个枪包可以同时属于多个主题包；应用时按并集去重。
* 索引自带 sha256，云端文件名带内容指纹，manifest 只引用、不把索引塞进 files。
* 所有写入都是临时文件 + os.replace，损坏时绝不覆盖旧索引。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Iterable, Mapping

FORMAT = "pulses-themes"
SCHEMA = 1
FILENAME = "_pulses_themes.json"
CLOUD_PREFIX = "_pulses_themes."
CLOUD_SUFFIX = ".cfg"
BACKUP_PREFIX = "_pulses_themes.backup-"
MAX_THEMES = 64
MAX_NAME_LEN = 40
MAX_DESCRIPTION_LEN = 500
MAX_GUNPACKS = 4000

_ID_RE = re.compile(r"^th_[0-9a-f]{8}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def is_metadata_name(name: str) -> bool:
    """主题索引及其备份不是枪包，扫描时必须排除。"""
    text = str(name or "")
    return text == FILENAME or text.startswith(BACKUP_PREFIX)


class ThemeError(ValueError):
    """主题索引不合法；消息直接给用户看。"""


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _canonical(data: dict) -> str:
    payload = {key: value for key, value in data.items()
               if key != "index_sha256"}
    return json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def checksum(data: dict) -> str:
    return hashlib.sha256(_canonical(data).encode("utf-8")).hexdigest()


def _new_id(existing: Iterable[str] = ()) -> str:
    used = set(existing)
    while True:
        value = "th_" + hashlib.sha1(
            f"{time.time_ns()}-{os.urandom(8).hex()}".encode()).hexdigest()[:8]
        if value not in used:
            return value


def _clean_name(value) -> str:
    text = str(value or "").strip()
    if not text:
        raise ThemeError("主题包名称不能为空")
    if len(text) > MAX_NAME_LEN:
        raise ThemeError(f"主题包名称太长（最多 {MAX_NAME_LEN} 个字符）")
    if _CONTROL_RE.search(text):
        raise ThemeError("主题包名称不能包含控制字符")
    return text


def _clean_description(value) -> str:
    text = str(value or "").strip()
    if len(text) > MAX_DESCRIPTION_LEN:
        raise ThemeError(f"主题包说明太长（最多 {MAX_DESCRIPTION_LEN} 个字符）")
    if _CONTROL_RE.search(text):
        raise ThemeError("主题包说明不能包含控制字符")
    return text


def _clean_gunpacks(value, allowed: set[str] | None) -> list[str]:
    if not isinstance(value, (list, tuple)):
        raise ThemeError("主题包的枪包列表格式不对")
    out: list[str] = []
    seen: set[str] = set()
    missing: list[str] = []
    for raw in value:
        name = str(raw or "").strip()
        if not name:
            continue
        if "/" in name or "\\" in name or name in (".", ".."):
            raise ThemeError(f"枪包名不能包含路径分隔符：{name}")
        key = name.casefold()
        if key in seen:
            continue
        seen.add(key)
        if allowed is not None and name not in allowed:
            missing.append(name)
            continue
        out.append(name)
    if missing:
        sample = "、".join(missing[:6]) + ("…" if len(missing) > 6 else "")
        raise ThemeError(f"有 {len(missing)} 个枪包在父预设里不存在：{sample}")
    if len(out) > MAX_GUNPACKS:
        raise ThemeError(f"一个主题包最多 {MAX_GUNPACKS} 个枪包")
    return out


def normalize(raw: dict, *, preset: str = "",
              gunpacks: Mapping | Iterable | None = None,
              verify: bool = True) -> dict:
    """校验并返回规范化副本。``gunpacks`` 为父预设允许的枪包名集合。"""
    if not isinstance(raw, dict):
        raise ThemeError("主题包索引不是对象")
    if str(raw.get("format") or "") != FORMAT:
        raise ThemeError("主题包索引格式标识不对")
    try:
        schema = int(raw.get("schema") or 0)
    except (TypeError, ValueError):
        raise ThemeError("主题包索引 schema 不合法")
    if schema > SCHEMA:
        raise ThemeError(
            f"主题包索引版本 {schema} 高于本程序支持的 {SCHEMA}，请升级软件")

    allowed: set[str] | None = None
    if gunpacks is not None:
        allowed = set(gunpacks.keys()) if isinstance(gunpacks, Mapping) else {
            str(item) for item in gunpacks}

    themes_raw = raw.get("themes")
    if not isinstance(themes_raw, list):
        raise ThemeError("主题包索引缺少 themes 数组")
    if len(themes_raw) > MAX_THEMES:
        raise ThemeError(f"主题包最多 {MAX_THEMES} 个")

    themes: list[dict] = []
    seen_ids: set[str] = set()
    seen_names: set[str] = set()
    for item in themes_raw:
        if not isinstance(item, dict):
            raise ThemeError("主题包条目不是对象")
        theme_id = str(item.get("id") or "").strip().lower()
        if not _ID_RE.match(theme_id):
            raise ThemeError("主题包 id 不合法")
        if theme_id in seen_ids:
            raise ThemeError(f"主题包 id 重复：{theme_id}")
        seen_ids.add(theme_id)
        name = _clean_name(item.get("name"))
        name_key = name.casefold()
        if name_key in seen_names:
            raise ThemeError(f"主题包名称重复：{name}")
        seen_names.add(name_key)
        packs = _clean_gunpacks(item.get("gunpacks"), allowed)
        if not packs:
            raise ThemeError(f"主题包「{name}」至少选择一个枪包")
        themes.append({
            "id": theme_id,
            "name": name,
            "description": _clean_description(item.get("description")),
            "gunpacks": packs,
            "created_at": str(item.get("created_at") or ""),
            "updated_at": str(item.get("updated_at") or ""),
        })

    out = {
        "format": FORMAT,
        "schema": SCHEMA,
        "preset": str(raw.get("preset") or preset or ""),
        "revision": max(1, int(raw.get("revision") or 1)),
        "updated_at": str(raw.get("updated_at") or ""),
        "themes": themes,
    }
    digest = str(raw.get("index_sha256") or "").strip().lower()
    if verify:
        if not digest:
            raise ThemeError("主题包索引缺少完整性校验")
        expected = checksum(out)
        if digest != expected:
            raise ThemeError("主题包索引完整性校验失败，内容可能被改动过")
        out["index_sha256"] = digest
    elif digest:
        out["index_sha256"] = digest
    return out


def empty(preset: str) -> dict:
    data = {
        "format": FORMAT,
        "schema": SCHEMA,
        "preset": str(preset or ""),
        "revision": 0,
        "updated_at": now_iso(),
        "themes": [],
    }
    data["index_sha256"] = checksum(data)
    return data


def create_theme(name: str, gunpacks: Iterable[str],
                 description: str = "") -> dict:
    return {
        "id": _new_id(),
        "name": _clean_name(name),
        "description": _clean_description(description),
        "gunpacks": [str(item).strip() for item in gunpacks
                     if str(item).strip()],
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }


def load(path: str | Path, *, preset: str = "",
         gunpacks: Mapping | Iterable | None = None,
         verify: bool = True) -> dict:
    file_path = Path(path)
    try:
        raw = json.loads(file_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise
    except (OSError, ValueError) as exc:
        raise ThemeError(f"主题包索引读取失败：{exc}")
    return normalize(raw, preset=preset, gunpacks=gunpacks, verify=verify)


def save(path: str | Path, data: dict, *, preset: str = "",
         gunpacks: Mapping | Iterable | None = None,
         bump_revision: bool = True) -> dict:
    """校验后原子写入；返回写入后的数据（含新 revision / sha256）。"""
    file_path = Path(path)
    current_revision = 0
    if bump_revision and file_path.is_file():
        try:
            current_revision = int(load(file_path, preset=preset,
                                        gunpacks=gunpacks).get("revision") or 0)
        except Exception:
            current_revision = 0
    clean = normalize(data, preset=preset or data.get("preset", ""),
                      gunpacks=gunpacks, verify=False)
    clean["preset"] = str(preset or clean.get("preset") or "")
    clean["revision"] = ((current_revision or clean.get("revision") or 0) + 1
                         if bump_revision else int(clean.get("revision") or 1))
    clean["updated_at"] = now_iso()
    clean.pop("index_sha256", None)
    clean["index_sha256"] = checksum(clean)
    _atomic_write(file_path, clean)
    return clean


def _atomic_write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".pulses-themes-",
                                     suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    finally:
        try:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
        except OSError:
            pass


def dump_bytes(data: dict) -> bytes:
    return json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")


def load_bytes(raw: bytes, *, preset: str = "",
               gunpacks: Mapping | Iterable | None = None) -> dict:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ThemeError(f"主题包索引不是合法 JSON：{exc}")
    return normalize(data, preset=preset, gunpacks=gunpacks, verify=True)


def file_sha256(data: dict) -> str:
    """云端实际文件字节的 sha256（与内部 index_sha256 不是一回事）。"""
    return hashlib.sha256(dump_bytes(data)).hexdigest()


def cloud_name(data: dict) -> str:
    return f"{CLOUD_PREFIX}{file_sha256(data)[:8]}{CLOUD_SUFFIX}"


def manifest_ref(data: dict, cloud_path: str | None = None) -> dict:
    payload = dump_bytes(data)
    return {
        "path": str(cloud_path or cloud_name(data)),
        "sha256": hashlib.sha256(payload).hexdigest(),
        "size": len(payload),
        "schema": int(data.get("schema") or SCHEMA),
        "revision": int(data.get("revision") or 0),
        "themes": len(data.get("themes") or []),
    }


def backup(path: str | Path) -> Path | None:
    source = Path(path)
    if not source.is_file():
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = source.with_name(f"{BACKUP_PREFIX}{stamp}.json")
    index = 1
    while target.exists():
        target = source.with_name(f"{BACKUP_PREFIX}{stamp}-{index}.json")
        index += 1
    target.write_bytes(source.read_bytes())
    return target


def by_id(data: dict) -> dict[str, dict]:
    return {str(item.get("id")): item for item in data.get("themes") or []}


def select(data: dict, theme_ids: Iterable[str] | None) -> list[dict]:
    """按 id 选主题；None 表示全部；未知 id 报错。"""
    themes = list(data.get("themes") or [])
    if theme_ids is None:
        return themes
    wanted = [str(item) for item in theme_ids]
    lookup = by_id(data)
    missing = [item for item in wanted if item not in lookup]
    if missing:
        raise ThemeError(f"主题包不存在：{', '.join(missing[:6])}")
    return [lookup[item] for item in wanted]


def union_gunpacks(data: dict, theme_ids: Iterable[str] | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for theme in select(data, theme_ids):
        for name in theme.get("gunpacks") or []:
            key = str(name).casefold()
            if key in seen:
                continue
            seen.add(key)
            out.append(str(name))
    return out


def stats(data: dict, all_gunpacks: Mapping | Iterable) -> dict:
    all_names = list(all_gunpacks.keys()) if isinstance(all_gunpacks, Mapping) \
        else [str(item) for item in all_gunpacks]
    allowed = {str(item).casefold() for item in all_names}
    counts: dict[str, int] = {}
    for theme in data.get("themes") or []:
        for name in theme.get("gunpacks") or []:
            key = str(name).casefold()
            counts[key] = counts.get(key, 0) + 1
    assigned = [name for name in all_names
                if counts.get(str(name).casefold(), 0) > 0]
    unassigned = [name for name in all_names
                  if counts.get(str(name).casefold(), 0) == 0]
    shared = [name for name in all_names
              if counts.get(str(name).casefold(), 0) > 1]
    unknown = [name for name, count in counts.items()
               if name not in allowed and count > 0]
    return {
        "total": len(all_names),
        "assigned": len(assigned),
        "unassigned": len(unassigned),
        "unassigned_names": unassigned[:20],
        "shared": len(shared),
        "shared_names": shared[:20],
        "unknown": len(unknown),
        "unknown_names": unknown[:20],
        "themes": len(data.get("themes") or []),
    }
