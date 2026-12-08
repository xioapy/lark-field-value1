"""双阶段 Markdown 与参数审核表产物。"""

from __future__ import annotations

import json
import re
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Iterable

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill

from models.task import Parameter
from features.parameter_extraction.markdown_merge_service import serialize_markdown


REVIEW_HEADERS = ["一级", "二级", "参数名称", "参数值", "是否新增", "人工保留"]


def safe_category_filename(category: str) -> str:
    sanitized = re.sub(r'[<>:"/\\|?*]+', "_", str(category).strip())
    return sanitized.rstrip(". ")[:100] or "未命名分类"


def _write_manifest_zip(files: Iterable[Path], output: Path, manifest: dict) -> Path:
    temporary = output.with_suffix(output.suffix + ".tmp")
    with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in files:
            archive.write(path, arcname=path.name)
        archive.writestr(
            "manifest.json",
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        )
    temporary.replace(output)
    return output


def build_stage_markdown_artifact(
    task_id: str,
    task_name: str,
    stage: str,
    markdown_by_category: dict[str, str],
    output_dir: Path,
    *,
    model: str,
    prompt_version: str,
) -> tuple[Path, list[Path]]:
    """生成单分类 Markdown 或多分类 ZIP。"""
    if stage not in {"识图合并", "新增参数合并", "统一参数合并"}:
        raise ValueError(f"未知 Markdown 阶段：{stage}")
    output_dir.mkdir(parents=True, exist_ok=True)
    files: list[Path] = []
    used_names: set[str] = set()
    for category, markdown in markdown_by_category.items():
        filename = f"{safe_category_filename(category)}-{stage}.md"
        if filename.casefold() in used_names:
            raise ValueError(f"分类生成了重复 Markdown 文件名：{filename}")
        used_names.add(filename.casefold())
        path = output_dir / filename
        path.write_text(str(markdown).strip() + "\n", encoding="utf-8")
        files.append(path)
    if len(files) == 1:
        return files[0], files
    archive_path = output_dir / f"{safe_category_filename(task_name)}-{stage}.zip"
    return _write_manifest_zip(
        files,
        archive_path,
        {
            "task_id": task_id,
            "stage": stage,
            "model": model,
            "prompt_version": prompt_version,
            "files": [{"category": category, "filename": path.name} for category, path in zip(markdown_by_category, files, strict=True)],
        },
    ), files


def _header_style(worksheet, width_by_column: list[int]) -> None:
    fill = PatternFill(start_color="1E3A5F", end_color="1E3A5F", fill_type="solid")
    font = Font(color="FFFFFF", bold=True)
    for cell in worksheet[1]:
        cell.fill = fill
        cell.font = font
        cell.alignment = Alignment(horizontal="center", vertical="center")
    worksheet.freeze_panes = "A2"
    worksheet.auto_filter.ref = worksheet.dimensions
    worksheet.sheet_view.showGridLines = False
    for index, width in enumerate(width_by_column, start=1):
        worksheet.column_dimensions[openpyxl.utils.get_column_letter(index)].width = width


def build_review_workbook(
    task_id: str,
    category: str,
    parameters: list[Parameter],
    output_path: Path,
    *,
    pipeline_version: int,
    prompt_version: str,
) -> Path:
    workbook = openpyxl.Workbook()
    review = workbook.active
    review.title = "审核表"
    review.append(REVIEW_HEADERS)
    for item in parameters:
        review.append([
            item.一级, item.二级, item.参数名称, item.参数值,
            bool(item.是否新增), bool(item.人工保留),
        ])
    _header_style(review, [18, 22, 24, 48, 12, 12])
    review.sheet_properties.pageSetUpPr.fitToPage = True

    metadata = workbook.create_sheet("_系统信息")
    metadata.append(["键", "值"])
    for key, value in [
        ("任务 ID", task_id),
        ("分类名称", category),
        ("流程版本", pipeline_version),
        ("提示词版本", prompt_version),
        ("生成时间", datetime.now().isoformat()),
        ("产物校验标识", "lark-field-value-review-v2"),
    ]:
        metadata.append([key, value])
    metadata.sheet_state = "hidden"

    output_path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(output_path)
    workbook.close()
    return output_path


def build_review_artifact(
    task_id: str,
    task_name: str,
    parameters_by_category: dict[str, list[Parameter]],
    output_dir: Path,
    *,
    pipeline_version: int,
    prompt_version: str,
) -> tuple[Path, list[Path]]:
    files: list[Path] = []
    for category, parameters in parameters_by_category.items():
        output_path = output_dir / f"{safe_category_filename(category)}.xlsx"
        build_review_workbook(
            task_id,
            category,
            parameters,
            output_path,
            pipeline_version=pipeline_version,
            prompt_version=prompt_version,
        )
        files.append(output_path)
    if len(files) == 1:
        return files[0], files
    archive = output_dir / f"{safe_category_filename(task_name)}-审核表.zip"
    return _write_manifest_zip(
        files,
        archive,
        {
            "task_id": task_id,
            "stage": "审核表",
            "files": [{"category": category, "filename": path.name} for category, path in zip(parameters_by_category, files, strict=True)],
        },
    ), files
