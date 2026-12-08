"""参数提取 Markdown 审计产物。"""

from __future__ import annotations

import json
import re
import shutil
import zipfile
from pathlib import Path
from typing import Any

from config import settings


def _safe_markdown_stem(image_path: str) -> str:
    stem = Path(image_path).stem.strip() or "image"
    sanitized = re.sub(r"[^\w\-.]+", "_", stem, flags=re.UNICODE)
    return sanitized.strip("._")[:80] or "image"


def build_markdown_artifact(
    task_id: str,
    extraction_targets: list[tuple[str, str]],
    extraction_results: dict[str, dict[str, Any]],
    *,
    allow_failed: bool = False,
    task_directory: Path | None = None,
) -> Path:
    """将逐图 Markdown 与脱敏清单打包为统一审计产物。"""
    artifact_dir = settings.TASKS_DIR / f"{task_id}_extraction_markdown"
    artifact_path = settings.TASKS_DIR / f"{task_id}_extraction_markdown.zip"
    if task_directory is not None:
        artifact_dir = task_directory / "markdown"
        artifact_path = task_directory / "zip" / "extraction_markdown.zip"
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    artifact_dir.mkdir(parents=True, exist_ok=True)
    manifest: list[dict[str, Any]] = []
    diagnostic_dir = task_directory / "json" if task_directory is not None else artifact_dir
    diagnostic_dir.mkdir(parents=True, exist_ok=True)
    packaged_diagnostics: list[Path] = []
    expected_files: set[str] = {"manifest.json"}

    for index, (image_path, category) in enumerate(extraction_targets):
        entry = extraction_results.get(str(index), {})
        status = str(entry.get("status") or "failed")
        manifest_entry: dict[str, Any] = {
            "index": index + 1,
            "image_name": Path(image_path).name,
            "category": category,
            "status": status,
            "parameter_count": len(entry.get("parameters") or []),
            "requested_engine": str(entry.get("requested_engine") or "ai"),
            "actual_engine": str(entry.get("actual_engine") or "ai"),
        }
        if entry.get("sku"):
            manifest_entry["sku"] = str(entry["sku"])
        for key in ("record_id", "table_id"):
            if entry.get(key):
                manifest_entry[key] = str(entry[key])
        if entry.get("record_id"):
            manifest_entry["image_path"] = str(Path(image_path).resolve())
        if entry.get("fallback_reason"):
            manifest_entry["fallback_reason"] = str(entry["fallback_reason"])
        if isinstance(entry.get("diagnostics"), dict):
            manifest_entry["diagnostics"] = entry["diagnostics"]
        if status == "completed" and "markdown" in entry:
            markdown = entry.get("markdown")
            if not isinstance(markdown, str):
                raise ValueError(f"图片 {index + 1} 的 Markdown 产物格式错误")
            filename = f"{index + 1:04d}_{_safe_markdown_stem(image_path)}.md"
            expected_files.add(filename)
            (artifact_dir / filename).write_text(markdown, encoding="utf-8")
            manifest_entry["markdown_file"] = filename
            diagnostic_files: dict[str, str] = {}
            for key, raw_path in (entry.get("diagnostic_files") or {}).items():
                source = Path(str(raw_path))
                if not source.is_file():
                    continue
                safe_key = re.sub(r"[^\w.-]+", "_", str(key), flags=re.UNICODE).strip("._") or "diagnostic"
                diagnostic_name = (
                    f"{index + 1:04d}_{_safe_markdown_stem(image_path)}__"
                    f"{safe_key}{source.suffix.lower() or '.json'}"
                )
                expected_files.add(diagnostic_name)
                destination = diagnostic_dir / diagnostic_name
                shutil.copyfile(source, destination)
                packaged_diagnostics.append(destination)
                diagnostic_files[str(key)] = diagnostic_name
            if diagnostic_files:
                manifest_entry["diagnostic_files"] = diagnostic_files
        elif allow_failed:
            manifest_entry["error"] = str(entry.get("error") or "提取失败")
        else:
            raise ValueError(f"图片 {index + 1} 缺少已通过解析的 Markdown 产物")
        manifest.append(manifest_entry)

    for path in artifact_dir.iterdir():
        if path.is_file() and path.name not in expected_files:
            path.unlink()
    manifest_path = diagnostic_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps({"images": manifest}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary_path = artifact_path.with_suffix(".zip.tmp")
    with zipfile.ZipFile(temporary_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(artifact_dir.iterdir(), key=lambda item: item.name):
            if path.is_file():
                archive.write(path, arcname=path.name)
        if task_directory is not None:
            archive.write(manifest_path, arcname="manifest.json")
            for path in packaged_diagnostics:
                archive.write(path, arcname=path.name)
    temporary_path.replace(artifact_path)
    return artifact_path
