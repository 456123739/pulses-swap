"""云端 manifest 修复：只重建清单，不碰任何枪包文件。

使用场景：云端 manifest 损坏（JSON 解析失败/内容被改），但开发者确认
云端枪包没有被改动、和本地一致。此时按“全部文件名一一对应”做防误触
校验，通过后只上传一份新 manifest。
"""
from __future__ import annotations

import os
import re

from .provider_lanzou import is_manifest_name, parse_size
from .publisher import cloud_name_for

_COPY_SUFFIX = re.compile(r"(?:\s*\(\d+\)|（\d+）)$")
_HEX8_SUFFIX = re.compile(r"^(.*)\.[0-9a-fA-F]{8}$")


def normalize_cloud_name(name: str) -> str:
    """把带指纹/网盘改名后缀的云端文件名还原成可比较的名字。

    ``foo.1a2b3c4d.zip``、``foo.1a2b3c4d(1).zip``、``foo.pulses.zip``
    都还原为 ``foo.zip``。只用于“名称是否匹配”的兜底比较，不用于写 manifest。
    """
    text = str(name or "").strip()
    stem, ext = os.path.splitext(text)
    for _ in range(3):
        before = stem
        stem = _COPY_SUFFIX.sub("", stem)
        if stem.lower().endswith(".pulses"):
            stem = stem[:-len(".pulses")]
        match = _HEX8_SUFFIX.match(stem)
        if match:
            stem = match.group(1)
        if stem == before:
            break
    return (stem + ext).lower()


def _entry_key(path: str) -> str:
    return str(path or "").replace("\\", "/").lower()


def _cloud_size(info: dict) -> int:
    try:
        if info.get("size_bytes") is not None:
            return max(0, int(info.get("size_bytes") or 0))
    except (TypeError, ValueError):
        pass
    try:
        return max(0, int(parse_size(str(info.get("size") or "0"))))
    except Exception:                               # noqa: BLE001
        return 0


def build_plan(entries: list[dict], cloud_files: list[dict], *,
               preset: str, version: str, generation: int,
               min_app: str = "", notes: str = "") -> dict:
    """比对本地条目与云端文件；全部一一对应才返回可上传的 manifest。"""
    clouds = [f for f in cloud_files
              if str(f.get("name") or "") and not is_manifest_name(f.get("name"))]
    entries = list(entries or [])
    local_by_path = {_entry_key(e.get("path")): e for e in entries}
    expected_by_name = {_entry_key(cloud_name_for(e)): e for e in entries}
    normalized_local: dict[str, list[dict]] = {}
    for entry in entries:
        normalized_local.setdefault(normalize_cloud_name(entry.get("path")),
                                    []).append(entry)

    matched: dict[str, dict] = {}       # entry path -> cloud info
    errors: list[str] = []
    extras: list[str] = []
    duplicates: list[str] = []

    for info in clouds:
        name = str(info.get("name") or "")
        entry = (local_by_path.get(_entry_key(name))
                 or expected_by_name.get(_entry_key(name)))
        if entry is None:
            candidates = normalized_local.get(normalize_cloud_name(name), [])
            if len(candidates) == 1:
                entry = candidates[0]
        if entry is None:
            extras.append(name)
            continue
        key = _entry_key(entry.get("path"))
        if key in matched:
            duplicates.append(name)
            continue
        matched[key] = info

    missing = [str(e.get("path")) for e in entries
               if _entry_key(e.get("path")) not in matched]
    if extras:
        errors.append(f"云端多出本地没有的文件 {len(extras)} 个")
    if missing:
        errors.append(f"云端缺少本地文件 {len(missing)} 个")
    if duplicates:
        errors.append(f"云端有重复/歧义文件 {len(duplicates)} 个")
    if errors:
        return {
            "ok": False,
            "preset": preset,
            "local_count": len(entries),
            "cloud_count": len(clouds),
            "matched_count": len(matched),
            "missing": missing,
            "extra": extras,
            "duplicates": duplicates,
            "message": "；".join(errors) + "。为避免误覆盖，未上传任何内容。",
        }

    files: list[dict] = []
    rows: list[dict] = []
    for entry in sorted(entries, key=lambda e: str(e.get("path") or "").lower()):
        info = matched[_entry_key(entry.get("path"))]
        cloud = str(info.get("name") or "")
        item = dict(entry)
        item.pop("packed_sha256", None)
        if cloud.lower() != _entry_key(entry.get("path")):
            item["cloud"] = cloud
        if item.get("type") == "folder":
            packed = _cloud_size(info)
            if packed:
                item["packed_size"] = packed
            # 文件夹的传输包摘要需要真正读云端 zip 才能算；修复清单不下载，
            # 因此省略它，下载后仍会用解压树的 sha256 做完整性校验。
        else:
            item["packed_size"] = int(item.get("size") or 0)
            item["packed_sha256"] = str(item.get("sha256") or "")
        files.append(item)
        rows.append({
            "path": entry.get("path"),
            "cloud": cloud,
            "type": entry.get("type") or "file",
            "size": int(entry.get("size") or 0),
            "cloud_size": _cloud_size(info),
        })

    manifest = {
        "name": preset,
        "version": version,
        "generation": max(0, int(generation or 0)),
        "min_app": min_app,
        "notes": notes or "云端清单修复（仅重建清单，未改动枪包）",
        "files": files,
    }
    return {
        "ok": True,
        "preset": preset,
        "local_count": len(entries),
        "cloud_count": len(clouds),
        "matched_count": len(matched),
        "version": version,
        "generation": manifest["generation"],
        "files": rows,
        "manifest": manifest,
        "message": f"本地 {len(entries)} 个枪包与云端 {len(clouds)} 个文件名称一一对应。",
    }
