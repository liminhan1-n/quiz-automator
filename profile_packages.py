"""Safe import/export for one portable quiz workflow profile and its templates."""

from __future__ import annotations

import copy
import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import uuid
import zipfile
from pathlib import Path, PurePosixPath


PACKAGE_FORMAT = "quiz-automator-profile"
PACKAGE_VERSION = 1
MAX_ARCHIVE_ENTRIES = 512
MAX_MANIFEST_BYTES = 4 * 1024 * 1024
MAX_SAMPLE_BYTES = 32 * 1024 * 1024
MAX_TOTAL_BYTES = 100 * 1024 * 1024


def _template_fields(config):
    templates = config.get("templates", {})
    if isinstance(templates, dict):
        for key in templates:
            yield templates, key
    pending = [config.get("custom_targets", []), config.get("workflow", [])]
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            pending.extend(node)
        elif isinstance(node, dict):
            if "template" in node:
                yield node, "template"
            pending.extend(node.values())


def _resolve_sample(value, project_dir):
    if not isinstance(value, (str, os.PathLike)):
        raise ValueError("方案中的样本路径格式无效。")
    project_dir = Path(project_dir).resolve()
    template_dir = (project_dir / "templates").resolve()
    path = Path(value)
    if not path.is_absolute():
        path = project_dir / path
    resolved = path.resolve()
    if not resolved.is_relative_to(template_dir):
        # Migrate older absolute references by retaining the complete path below
        # their former templates directory; never match by basename alone.
        for parent in path.parents:
            if parent.name.casefold() == "templates":
                candidate = (template_dir / path.relative_to(parent)).resolve()
                if candidate.is_file():
                    resolved = candidate
                break
    if not resolved.is_relative_to(template_dir):
        raise ValueError(f"样本必须位于方案工程的 templates 目录内：{value}")
    if not resolved.is_file():
        raise ValueError(f"方案引用的样本不存在：{resolved}")
    return resolved


def _safe_archive_sample_name(name):
    if not isinstance(name, str) or "\\" in name:
        return False
    path = PurePosixPath(name)
    return (
        not path.is_absolute()
        and len(path.parts) == 2
        and path.parts[0] == "samples"
        and path.parts[1] not in ("", ".", "..")
        and ":" not in path.parts[1]
    )


def export_profile_package(profile_name, config, project_dir, destination):
    """Write a single profile and the exact set of templates it references."""
    if not isinstance(profile_name, str) or not profile_name.strip():
        raise ValueError("方案名称不能为空。")
    root = Path(project_dir).resolve()
    packaged_config = copy.deepcopy(config)
    sample_bytes = {}
    path_map = {}
    manifest_samples = []

    for owner, key in _template_fields(packaged_config):
        value = owner.get(key)
        if not value:
            continue
        sample_path = _resolve_sample(value, root)
        if sample_path not in path_map:
            suffix = sample_path.suffix.lower()
            if not re.fullmatch(r"\.[a-z0-9]{1,10}", suffix):
                suffix = ".bin"
            archive_name = f"samples/sample_{len(path_map) + 1:04d}{suffix}"
            data = sample_path.read_bytes()
            if len(data) > MAX_SAMPLE_BYTES:
                raise ValueError(f"样本文件超过 32 MiB，无法打包：{sample_path.name}")
            path_map[sample_path] = archive_name
            sample_bytes[archive_name] = data
            manifest_samples.append({
                "path": archive_name,
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            })
        owner[key] = path_map[sample_path]

    if sum(map(len, sample_bytes.values())) > MAX_TOTAL_BYTES:
        raise ValueError("方案引用的样本总大小超过 100 MiB，无法打包。")
    manifest = {
        "format": PACKAGE_FORMAT,
        "version": PACKAGE_VERSION,
        "profile_name": profile_name.strip(),
        "config": packaged_config,
        "samples": manifest_samples,
    }
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    if len(manifest_bytes) > MAX_MANIFEST_BYTES:
        raise ValueError("方案配置过大，无法打包。")

    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + f".{uuid.uuid4().hex}.tmp")
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", manifest_bytes)
            for archive_name, data in sample_bytes.items():
                archive.writestr(archive_name, data)
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)
    return destination


def _read_and_validate_package(package_path):
    try:
        with zipfile.ZipFile(package_path, "r") as archive:
            infos = archive.infolist()
            if len(infos) > MAX_ARCHIVE_ENTRIES:
                raise ValueError("方案包包含的文件数量过多。")
            names = [info.filename for info in infos]
            if len(names) != len(set(names)):
                raise ValueError("方案包包含重复文件名。")
            by_name = {}
            for info in infos:
                mode = (info.external_attr >> 16) & 0xFFFF
                if stat.S_ISLNK(mode) or info.is_dir():
                    raise ValueError("方案包不能包含目录项或符号链接。")
                name = info.filename
                if name != "manifest.json" and not _safe_archive_sample_name(name):
                    raise ValueError(f"方案包包含不安全路径：{name}")
                if info.file_size < 0 or info.file_size > MAX_SAMPLE_BYTES:
                    raise ValueError(f"方案包文件超过 32 MiB：{name}")
                if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    raise ValueError(f"方案包使用了不支持的压缩方式：{name}")
                by_name[name] = info
            if "manifest.json" not in by_name:
                raise ValueError("方案包缺少 manifest.json。")
            manifest_info = by_name["manifest.json"]
            if manifest_info.file_size > MAX_MANIFEST_BYTES:
                raise ValueError("方案包清单超过 4 MiB。")
            total_size = sum(info.file_size for info in infos if info.filename != "manifest.json")
            if total_size > MAX_TOTAL_BYTES:
                raise ValueError("方案包样本总大小超过 100 MiB。")
            manifest = json.loads(archive.read(manifest_info).decode("utf-8"))
            if not isinstance(manifest, dict) or manifest.get("format") != PACKAGE_FORMAT:
                raise ValueError("这不是自动答题助手方案包。")
            if manifest.get("version") != PACKAGE_VERSION:
                raise ValueError(f"不支持的方案包版本：{manifest.get('version')}")
            profile_name = manifest.get("profile_name")
            config = manifest.get("config")
            records = manifest.get("samples")
            if not isinstance(profile_name, str) or not profile_name.strip() or not isinstance(config, dict):
                raise ValueError("方案包中的方案信息无效。")
            if not isinstance(records, list) or len(records) > MAX_ARCHIVE_ENTRIES - 1:
                raise ValueError("方案包中的样本清单无效。")

            sample_data = {}
            for record in records:
                if not isinstance(record, dict):
                    raise ValueError("方案包中的样本记录无效。")
                name = record.get("path")
                if not _safe_archive_sample_name(name) or name in sample_data:
                    raise ValueError("方案包中的样本路径无效或重复。")
                info = by_name.get(name)
                if info is None or info.file_size != record.get("size"):
                    raise ValueError(f"方案包样本缺失或大小不匹配：{name}")
                data = archive.read(info)
                digest = hashlib.sha256(data).hexdigest()
                if not isinstance(record.get("sha256"), str) or digest != record["sha256"].lower():
                    raise ValueError(f"方案包样本校验失败：{name}")
                sample_data[name] = data

            actual_sample_names = {name for name in by_name if name.startswith("samples/")}
            if actual_sample_names != set(sample_data):
                raise ValueError("方案包含有未列入校验清单的样本文件。")
            referenced = set()
            for owner, key in _template_fields(config):
                value = owner.get(key)
                if not value:
                    continue
                if not _safe_archive_sample_name(value) or value not in sample_data:
                    raise ValueError(f"方案引用了清单中不存在的样本：{value}")
                referenced.add(value)
            if referenced != set(sample_data):
                raise ValueError("方案包包含未被方案引用的样本。")
            return profile_name.strip(), config, sample_data
    except zipfile.BadZipFile as exc:
        raise ValueError("方案包不是有效 ZIP 文件。") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("方案包清单不是有效 UTF-8 JSON。") from exc


def import_profile_package(package_path, project_dir):
    """Validate a package, install its samples without overwriting, and return its profile."""
    profile_name, config, sample_data = _read_and_validate_package(package_path)
    root = Path(project_dir).resolve()
    shared_root = root / "templates" / "shared"
    shared_root.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".import-", dir=shared_root))
    final_dir = shared_root / uuid.uuid4().hex
    try:
        for archive_name, data in sample_data.items():
            relative_name = PurePosixPath(archive_name).parts[1]
            target = temporary / relative_name
            target.write_bytes(data)
        temporary.replace(final_dir)
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise

    sample_map = {
        archive_name: str((final_dir / PurePosixPath(archive_name).parts[1]).resolve())
        for archive_name in sample_data
    }
    imported_config = copy.deepcopy(config)
    for owner, key in _template_fields(imported_config):
        value = owner.get(key)
        if value:
            owner[key] = sample_map[value]
    return profile_name, imported_config, final_dir


def unique_profile_name(base_name, existing_names):
    """Choose a readable non-conflicting name without replacing a local profile."""
    base_name = str(base_name).strip() or "导入方案"
    if base_name not in existing_names:
        return base_name
    candidate = f"{base_name}（导入）"
    if candidate not in existing_names:
        return candidate
    index = 2
    while f"{base_name}（导入 {index}）" in existing_names:
        index += 1
    return f"{base_name}（导入 {index}）"


def export_all_profiles(profiles_path, project_dir, output_dir):
    """Export every profile from the on-disk profile store as its own ZIP."""
    profiles_path = Path(profiles_path)
    payload = json.loads(profiles_path.read_text(encoding="utf-8"))
    profiles = payload.get("profiles") if isinstance(payload, dict) else None
    if not isinstance(profiles, dict) or not profiles:
        raise ValueError("没有找到可导出的方案。")
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    used_names = set()
    results = []
    for profile_name, config in profiles.items():
        if not isinstance(config, dict):
            raise ValueError(f"方案配置无效：{profile_name}")
        safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(profile_name)).strip(" .") or "方案"
        filename = f"{safe_name}.quiz-profile.zip"
        index = 2
        while filename.casefold() in used_names:
            filename = f"{safe_name}_{index}.quiz-profile.zip"
            index += 1
        used_names.add(filename.casefold())
        results.append(export_profile_package(profile_name, config, project_dir, output_dir / filename))
    return results


def main():
    parser = argparse.ArgumentParser(description="将方案配置分别导出为可分享的 ZIP 包。")
    parser.add_argument("--profiles", required=True, help="quiz_automator_profiles.json 路径")
    parser.add_argument("--project", required=True, help="包含 templates 目录的工程目录")
    parser.add_argument("--output", required=True, help="ZIP 分享包输出目录")
    args = parser.parse_args()
    results = export_all_profiles(args.profiles, args.project, args.output)
    print(f"已导出 {len(results)} 个方案包到：{Path(args.output).resolve()}")
    for result in results:
        print(result.name)


if __name__ == "__main__":
    main()
