"""设计部门详情页字段查询目录与 SKU 分类导入。"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from datetime import datetime
from io import BytesIO
from functools import lru_cache
from pathlib import Path, PureWindowsPath
from typing import Any

import openpyxl
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from config import settings
from models.task import Parameter
from schemas.task import (
    DetailCategoryImportState,
    DetailSkuCategory,
    DetailSkuCategoryConflict,
    DetailSkuCategoryDecision,
    DetailSkuParameter,
    SimilarityGroup,
    SimilarityGroupMember,
    Task,
    TaskConfigSnapshot,
)
from features.shared.parameter_matcher import normalize_sku, parameter_key
from features.shared.parameter_path import parse_parameter_path
from features.parameter_extraction.image_location_parser import ImageLocationParser
from features.detail_catalog.detail_path_index_service import (
    active_mapping_map,
    effective_category_map,
    indexed_categories,
    indexed_path_options,
    invalidate_path_index,
    schedule_path_index_rebuild,
    source_names_by_path,
)


ACTIVE = "active"
ACTION_MAP = "map"
DECISION_MANUAL = "manual"
DECISION_INFERRED = "inferred"
MAX_IMPORT_SIZE = 20 * 1024 * 1024
HEADER_SCAN_ROWS = 50

# 分类文件来自不同业务模板，首行可能是标题、说明或合并单元格，而非真正字段名。
# 用常见字段名为表头行打分，避免把「序号」或标题行误当成可选列。
HEADER_KEYWORDS = (
    "大类",
    "小类",
    "sku",
    "商品编号",
    "产品编号",
    "产品线",
    "产品类",
    "分类",
)


def _state(db: Session, *, persist: bool = False) -> DetailCategoryImportState:
    state = db.get(DetailCategoryImportState, 1)
    if state is None:
        state = DetailCategoryImportState(
            id=1,
            version=0,
            row_count=0,
            updated_at=None,
        )
        if persist:
            db.add(state)
            db.flush()
    return state


def category_import_status(db: Session) -> dict[str, Any]:
    state = _state(db)
    return {
        "version": state.version,
        "source_file": state.source_file or "",
        "sheet_name": state.sheet_name or "",
        "major_column": state.major_column or "",
        "minor_column": state.minor_column or "",
        "sku_column": state.sku_column or "",
        "row_count": state.row_count,
        "updated_at": state.updated_at.isoformat() if state.updated_at else None,
    }


def _load_workbook(content: bytes):
    if not content:
        raise ValueError("上传文件为空")
    if len(content) > MAX_IMPORT_SIZE:
        raise ValueError("分类文件不能超过 20 MB")
    try:
        workbook = openpyxl.load_workbook(BytesIO(content), read_only=True, data_only=True)
        # 部分业务 Excel 的 worksheet dimension 元数据被写成仅 A 列；流式读取会
        # 因此只枚举出“序号”。重置范围后由 openpyxl 扫描真实单元格，保留流式读取
        # 的低内存优势。
        for worksheet in workbook.worksheets:
            reset_dimensions = getattr(worksheet, "reset_dimensions", None)
            if callable(reset_dimensions):
                reset_dimensions()
        return workbook
    except Exception as error:
        raise ValueError("无法读取分类 Excel，请确认文件未损坏") from error


def _header_text(value: Any) -> str:
    return str(value or "").strip()


def _find_header_row(
    worksheet,
    *,
    requested_columns: list[str] | None = None,
) -> tuple[int, list[str]]:
    """在工作表前若干行中定位真实表头。

    兼容首行是标题或序号的业务模板；若调用方已给出列名，则优先定位同时包含
    全部所选列的一行，保证预览与最终导入解析同一张表头。
    """
    requested = set(requested_columns or [])
    best: tuple[int, int, list[str]] | None = None
    fallback: tuple[int, list[str]] | None = None

    for row_number, values in enumerate(
        worksheet.iter_rows(min_row=1, max_row=HEADER_SCAN_ROWS, values_only=True),
        start=1,
    ):
        headers = [_header_text(value) for value in values]
        populated = [header for header in headers if header]
        if not populated:
            continue
        if fallback is None:
            fallback = (row_number, headers)
        if requested and requested.issubset(set(headers)):
            return row_number, headers

        keyword_score = sum(
            1 for header in populated
            if any(keyword in header.casefold() for keyword in HEADER_KEYWORDS)
        )
        # 表头关键字优先级远高于列数；列数仅用于在同类候选行中决胜。
        score = keyword_score * 100 + len(populated)
        if best is None or score > best[0]:
            best = (score, row_number, headers)

    if requested:
        raise ValueError(f"找不到包含所选列的表头行：{'、'.join(requested_columns or [])}")
    if best is not None:
        return best[1], best[2]
    if fallback is not None:
        return fallback
    raise ValueError("工作表为空")


def inspect_category_workbook(content: bytes) -> dict[str, Any]:
    workbook = _load_workbook(content)
    sheets: list[dict[str, Any]] = []
    try:
        for worksheet in workbook.worksheets:
            header_row, headers = _find_header_row(worksheet)
            samples = []
            for values in worksheet.iter_rows(min_row=header_row + 1, values_only=True):
                if not any(value not in (None, "") for value in values):
                    continue
                samples.append({
                    headers[index]: value
                    for index, value in enumerate(values[:len(headers)])
                    if index < len(headers) and headers[index]
                })
                if len(samples) >= 5:
                    break
            sheets.append({
                "name": worksheet.title,
                "headers": headers,
                "header_row": header_row,
                "samples": samples,
            })
    finally:
        workbook.close()
    return {"file_hash": hashlib.sha256(content).hexdigest(), "sheets": sheets}


def _parse_category_rows(
    content: bytes,
    *,
    sheet_name: str,
    major_column: str,
    minor_column: str,
    sku_column: str,
) -> tuple[list[dict[str, Any]], list[str], int, dict[str, int]]:
    workbook = _load_workbook(content)
    try:
        if sheet_name not in workbook.sheetnames:
            raise ValueError(f"工作表不存在：{sheet_name}")
        worksheet = workbook[sheet_name]
        requested = [major_column, minor_column, sku_column]
        header_row, headers = _find_header_row(
            worksheet,
            requested_columns=requested,
        )
        populated_headers = [header for header in headers if header]
        if not populated_headers:
            raise ValueError("表头行没有可用列标题")
        if len(set(populated_headers)) != len(populated_headers):
            raise ValueError("分类 Excel 存在重复列名")
        missing = [name for name in requested if name not in headers]
        if missing:
            raise ValueError(f"找不到所选列：{'、'.join(missing)}")
        indexes = {name: headers.index(name) for name in requested}
        accepted: dict[str, dict[str, Any]] = {}
        errors: list[str] = []
        duplicate_count = 0
        skipped_without_sku_count = 0
        unclassified_sku_count = 0
        for row_number, values in enumerate(
            worksheet.iter_rows(min_row=header_row + 1, values_only=True),
            start=header_row + 1,
        ):
            if not any(value not in (None, "") for value in values):
                continue
            major = str(values[indexes[major_column]] or "").strip()
            minor = str(values[indexes[minor_column]] or "").strip()
            sku = normalize_sku(values[indexes[sku_column]])
            if not sku:
                # 没有 SKU 无法建立分类关系，忽略该行的分类文本。
                skipped_without_sku_count += 1
                continue
            if not major or not minor:
                # SKU 仍可在详情字段查询中以“未分类”状态人工处理；不将不完整
                # 分类关系写入 DetailSkuCategory。
                unclassified_sku_count += 1
                continue
            previous = accepted.get(sku)
            if previous:
                if (previous["major_category"], previous["minor_category"]) != (major, minor):
                    errors.append(
                        f"SKU {sku} 同时属于 {previous['major_category']}/{previous['minor_category']} "
                        f"和 {major}/{minor}"
                    )
                else:
                    duplicate_count += 1
                continue
            accepted[sku] = {
                "sku": sku,
                "major_category": major,
                "minor_category": minor,
                "source_row": row_number,
            }
        return list(accepted.values()), errors, duplicate_count, {
            "skipped_without_sku_count": skipped_without_sku_count,
            "unclassified_sku_count": unclassified_sku_count,
        }
    finally:
        workbook.close()


def preview_category_import(
    db: Session,
    content: bytes,
    *,
    sheet_name: str,
    major_column: str,
    minor_column: str,
    sku_column: str,
) -> dict[str, Any]:
    rows, errors, duplicate_count, skipped = _parse_category_rows(
        content,
        sheet_name=sheet_name,
        major_column=major_column,
        minor_column=minor_column,
        sku_column=sku_column,
    )
    state = _state(db)
    return {
        "valid": not errors and bool(rows),
        "file_hash": hashlib.sha256(content).hexdigest(),
        "expected_version": state.version,
        "row_count": len(rows),
        "duplicate_count": duplicate_count,
        **skipped,
        "major_count": len({row["major_category"] for row in rows}),
        "minor_count": len({(row["major_category"], row["minor_category"]) for row in rows}),
        "errors": errors[:100] or ([] if rows else ["分类 Excel 没有有效数据行"]),
        "sample": rows[:10],
    }


def replace_category_import(
    db: Session,
    content: bytes,
    *,
    filename: str,
    sheet_name: str,
    major_column: str,
    minor_column: str,
    sku_column: str,
    expected_hash: str,
    expected_version: int,
    overwrite_manual: bool = False,
) -> dict[str, Any]:
    actual_hash = hashlib.sha256(content).hexdigest()
    if actual_hash != expected_hash:
        raise ValueError("文件内容已变化，请重新预览")
    state = _state(db, persist=True)
    if state.version != expected_version:
        raise ValueError("分类版本已变化，请重新预览")
    rows, errors, duplicate_count, skipped = _parse_category_rows(
        content,
        sheet_name=sheet_name,
        major_column=major_column,
        minor_column=minor_column,
        sku_column=sku_column,
    )
    if errors or not rows:
        raise ValueError((errors or ["分类 Excel 没有有效数据行"])[0])

    next_version = state.version + 1
    db.query(DetailSkuCategory).delete(synchronize_session=False)
    db.add_all([
        DetailSkuCategory(**row, import_version=next_version)
        for row in rows
    ])
    if overwrite_manual:
        imported_skus = {row["sku"] for row in rows}
        for decision in db.query(DetailSkuCategoryDecision).filter(
            DetailSkuCategoryDecision.origin == DECISION_MANUAL
        ).all():
            if decision.sku in imported_skus:
                db.delete(decision)
    state.version = next_version
    state.source_file = filename
    state.sheet_name = sheet_name
    state.major_column = major_column
    state.minor_column = minor_column
    state.sku_column = sku_column
    state.row_count = len(rows)
    state.file_hash = actual_hash
    state.updated_at = datetime.now()
    db.flush()
    refresh_detail_category_reviews(db)
    invalidate_path_index(db, full=True)
    db.commit()
    schedule_path_index_rebuild()
    return {
        **category_import_status(db),
        "duplicate_count": duplicate_count,
        "manual_overwritten": overwrite_manual,
        "major_rule_changes": 0,  # 保留既有响应字段；分类导入不再生成映射规则。
        **skipped,
    }


def _task_parent_id(db: Session, task_id: str) -> str:
    snapshot = db.query(TaskConfigSnapshot).filter(
        TaskConfigSnapshot.task_id == task_id
    ).first()
    if not snapshot:
        return ""
    try:
        config = json.loads(snapshot.config_json or "{}")
    except (TypeError, json.JSONDecodeError):
        return ""
    direct = str(config.get("source_task_id") or "").strip()
    if direct:
        return direct
    for key in ("resume_from_markdown", "rerun_by_skus"):
        nested = config.get(key)
        if isinstance(nested, dict):
            parent = str(nested.get("source_task_id") or "").strip()
            if parent:
                return parent
    return ""


def _root_task_id(db: Session, task_id: str, cache: dict[str, str]) -> str:
    if task_id in cache:
        return cache[task_id]
    chain: list[str] = []
    cursor = task_id
    visited: set[str] = set()
    while cursor and cursor not in visited and len(visited) < 50:
        visited.add(cursor)
        chain.append(cursor)
        parent = _task_parent_id(db, cursor)
        if not parent:
            break
        cursor = parent
    root = chain[-1] if chain else task_id
    for item in chain:
        cache[item] = root
    return root


def refresh_detail_category_reviews(db: Session) -> dict[str, int]:
    """按续跑/重跑任务链重建自动推断和待人工处理项。"""
    sticky_conflicts = {
        row.sku: row.conflict_type
        for row in db.query(DetailSkuCategoryConflict).all()
    }
    db.query(DetailSkuCategoryConflict).delete(synchronize_session=False)
    db.query(DetailSkuCategoryDecision).filter(
        DetailSkuCategoryDecision.origin == DECISION_INFERRED
    ).delete(synchronize_session=False)
    db.flush()

    categories = effective_category_map(db)
    task_cache: dict[str, str] = {}
    grouped: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"classified": defaultdict(list), "missing": {}}
    )
    for source_task_id, sku in db.query(
        DetailSkuParameter.source_task_id,
        DetailSkuParameter.sku,
    ).distinct().all():
        root_task_id = _root_task_id(db, source_task_id, task_cache)
        if sku in categories:
            grouped[root_task_id]["classified"][categories[sku]].append(sku)
        else:
            grouped[root_task_id]["missing"][sku] = source_task_id

    inferred = conflicts = no_evidence = 0
    for root_task_id, group in grouped.items():
        missing: dict[str, str] = group["missing"]
        if not missing:
            continue
        classified: dict[tuple[str, str], list[str]] = group["classified"]
        sticky_missing = {
            sku: source_task_id for sku, source_task_id in missing.items()
            if sku in sticky_conflicts
        }
        fresh_missing = {
            sku: source_task_id for sku, source_task_id in missing.items()
            if sku not in sticky_conflicts
        }
        if len(classified) == 1 and fresh_missing:
            (major, minor), _examples = next(iter(classified.items()))
            db.add_all([
                DetailSkuCategoryDecision(
                    sku=sku,
                    major_category=major,
                    minor_category=minor,
                    origin=DECISION_INFERRED,
                    root_task_id=root_task_id,
                    source_task_id=source_task_id,
                )
                for sku, source_task_id in fresh_missing.items()
            ])
            inferred += len(fresh_missing)
            fresh_missing = {}

        candidates = [
            {
                "major": major,
                "minor": minor,
                "sku_count": len(skus),
                "examples": sorted(skus)[:5],
            }
            for (major, minor), skus in sorted(classified.items())
        ]
        conflict_type = "multiple" if len(candidates) > 1 else "no_evidence"
        if not candidates:
            no_evidence += len(fresh_missing) + len(sticky_missing)
        payload = json.dumps(candidates, ensure_ascii=False)
        conflict_rows = [
            DetailSkuCategoryConflict(
                sku=sku,
                root_task_id=root_task_id,
                source_task_id=source_task_id,
                conflict_type=("manual_required" if candidates else sticky_conflicts.get(sku, conflict_type)),
                candidates_json=payload,
            )
            for sku, source_task_id in sticky_missing.items()
        ]
        if len(classified) != 1:
            conflict_rows.extend([
                DetailSkuCategoryConflict(
                    sku=sku,
                    root_task_id=root_task_id,
                    source_task_id=source_task_id,
                    conflict_type=conflict_type,
                    candidates_json=payload,
                )
                for sku, source_task_id in fresh_missing.items()
            ])
        db.add_all(conflict_rows)
        conflicts += len(conflict_rows)
    db.flush()
    return {
        "inferred": inferred,
        "conflicts": conflicts,
        "no_evidence": no_evidence,
    }


def list_category_reviews(db: Session) -> dict[str, Any]:
    grouped: dict[str, dict[str, Any]] = {}
    rows = db.query(DetailSkuCategoryConflict).order_by(
        DetailSkuCategoryConflict.root_task_id,
        DetailSkuCategoryConflict.sku,
    ).all()
    for row in rows:
        item = grouped.get(row.root_task_id)
        if item is None:
            task = db.get(Task, row.root_task_id)
            try:
                candidates = json.loads(row.candidates_json or "[]")
            except (TypeError, json.JSONDecodeError):
                candidates = []
            item = {
                "root_task_id": row.root_task_id,
                "task_name": task.name if task else row.root_task_id,
                "conflict_type": row.conflict_type,
                "candidates": candidates,
                "skus": [],
            }
            grouped[row.root_task_id] = item
        item["skus"].append(row.sku)
    return {
        "items": list(grouped.values()),
        "pending_skus": len(rows),
        "pending_tasks": len(grouped),
    }


def resolve_category_reviews(
    db: Session,
    *,
    skus: list[str],
    major: str,
    minor: str,
) -> dict[str, Any]:
    normalized = list(dict.fromkeys(normalize_sku(sku) for sku in skus if normalize_sku(sku)))
    major = str(major or "").strip()
    minor = str(minor or "").strip()
    if not normalized:
        raise ValueError("至少选择一个待处理 SKU")
    if not major or not minor:
        raise ValueError("大类和小类不能为空")
    conflicts = {
        row.sku: row
        for row in db.query(DetailSkuCategoryConflict).filter(
            DetailSkuCategoryConflict.sku.in_(normalized)
        ).all()
    }
    missing = [sku for sku in normalized if sku not in conflicts]
    if missing:
        raise ValueError(f"SKU 已不在待处理列表：{'、'.join(missing[:5])}")
    for sku in normalized:
        conflict = conflicts[sku]
        decision = db.get(DetailSkuCategoryDecision, sku)
        if decision is None:
            decision = DetailSkuCategoryDecision(sku=sku)
            db.add(decision)
        decision.major_category = major
        decision.minor_category = minor
        decision.origin = DECISION_MANUAL
        decision.root_task_id = conflict.root_task_id
        decision.source_task_id = conflict.source_task_id
        decision.updated_at = datetime.now()
    db.flush()
    refresh_detail_category_reviews(db)
    invalidate_path_index(db, categories={(major, minor)})
    db.commit()
    schedule_path_index_rebuild()
    return {"updated": len(normalized), **list_category_reviews(db)}


def replace_sku_catalog_from_contexts(
    db: Session,
    contexts: list[dict[str, Any]],
    *,
    task_id: str,
    completed_at: datetime,
    replace_same_task: bool = False,
) -> dict[str, int]:
    """使用一个已完成 SKU 字段审核任务原子刷新其中每个 SKU。"""
    by_sku: dict[str, dict[str, Any]] = {}
    for context in contexts:
        sku = normalize_sku(context.get("sku"))
        if sku and context.get("parameters"):
            by_sku[sku] = context
    updated = skipped = parameter_count = 0
    for sku, context in by_sku.items():
        existing = db.query(DetailSkuParameter).filter(
            DetailSkuParameter.sku == sku
        ).order_by(DetailSkuParameter.source_completed_at.desc()).first()
        if existing and existing.source_completed_at > completed_at:
            skipped += 1
            continue
        if existing and existing.source_task_id == task_id and not replace_same_task:
            skipped += 1
            continue
        db.query(DetailSkuParameter).filter(DetailSkuParameter.sku == sku).delete(
            synchronize_session=False
        )
        rows: list[DetailSkuParameter] = []
        for position, raw in enumerate(context.get("parameters") or [], start=1):
            parameter = raw if isinstance(raw, Parameter) else Parameter.model_validate(raw)
            rows.append(DetailSkuParameter(
                sku=sku,
                position=position,
                source_path=parameter_key(parameter),
                parameter_value=str(parameter.参数值 or ""),
                source_task_id=task_id,
                source_table_name=str(context.get("table_name") or context.get("category") or ""),
                source_file=str(context.get("source_file") or ""),
                source_completed_at=completed_at,
            ))
        db.add_all(rows)
        updated += 1
        parameter_count += len(rows)
    db.flush()
    return {"updated_skus": updated, "skipped_skus": skipped, "parameters": parameter_count}


def _backfill_fill_catalog(db: Session) -> dict[str, int]:
    """只补录已完成填写任务的缺失 SKU，原始 Markdown 不覆盖现有目录。"""
    from features.value_fill.fill_markdown_resume_service import _load_entries
    from features.parameter_extraction.markdown_merge_service import parse_markdown

    report = {"tasks": 0, "updated_skus": 0, "parameters": 0, "invalid": 0}
    existing = {sku for (sku,) in db.query(DetailSkuParameter.sku).distinct().all()}
    tasks = db.query(Task).join(TaskConfigSnapshot).filter(
        Task.status == "completed", TaskConfigSnapshot.task_type == "fill_parameters",
    ).order_by(Task.completed_at.desc(), Task.id).all()
    for task in tasks:
        directory = settings.TASKS_DIR / f"{task.id}_extraction_markdown"
        if not (directory / "manifest.json").is_file() or not task.completed_at:
            continue
        try:
            entries = _load_entries(directory)
        except (OSError, ValueError, TypeError):
            report["invalid"] += 1
            continue
        contexts = []
        for entry in entries:
            sku = entry.sku
            numbers = re.findall(r"(?<!\d)\d{12}(?!\d)", sku)
            if len(numbers) == 1 and numbers[0] in existing:
                sku = numbers[0]
            if sku in existing:
                continue
            source = directory / entry.markdown_file
            try:
                parameters = parse_markdown(source.read_text(encoding="utf-8"),
                                            source_label=source.name, allow_empty_values=True)
            except (OSError, ValueError, TypeError):
                report["invalid"] += 1
                continue
            contexts.append({"sku": sku, "table_name": re.sub(r"\s+完成\s*\d*$", "", entry.category),
                             "source_file": str(source), "parameters": parameters})
        if contexts:
            result = replace_sku_catalog_from_contexts(
                db, contexts, task_id=task.id, completed_at=task.completed_at,
            )
            existing.update(context["sku"] for context in contexts)
            report["tasks"] += 1
            for key in ("updated_skus", "parameters"):
                report[key] += result[key]
    return report


def backfill_detail_sku_catalog(db: Session) -> dict[str, int]:
    """从历史已完成字段审核任务幂等回填 SKU 参数目录。"""
    report = {
        "tasks": 0,
        "recovered_reopened_tasks": 0,
        "updated_skus": 0,
        "skipped_skus": 0,
        "parameters": 0,
        "invalid": 0,
    }
    from features.review_data.field_task_artifacts import task_json_path
    context_files = list(settings.TASKS_DIR.glob("*_sku_contexts.json")) + list(settings.TASKS_DIR.glob("*/json/*_sku_contexts.json"))
    for contexts_path in context_files:
        task_id = contexts_path.name.removesuffix("_sku_contexts.json")
        order_path = task_json_path(task_id, "field_order_review")
        result_path = task_json_path(task_id, "result")
        task = db.get(Task, task_id)
        if not task or not order_path.is_file():
            continue
        try:
            order_review = json.loads(order_path.read_text(encoding="utf-8"))
            currently_completed = task.status == "completed" and order_review.get("status") == "completed"
            previously_completed = False
            if not currently_completed and result_path.is_file():
                result = json.loads(result_path.read_text(encoding="utf-8"))
                summary = result.get("summary") if isinstance(result, dict) else None
                previously_completed = bool(
                    isinstance(summary, dict)
                    and result.get("sku_review_artifact")
                    and result.get("order_review_artifact")
                    and int(summary.get("sku_count") or 0) > 0
                    and int(summary.get("field_count") or 0) > 0
                    # 当前上下文若比最后一次完整结果更新，可能正在重新提取，不能把草稿回填。
                    and contexts_path.stat().st_mtime_ns <= result_path.stat().st_mtime_ns
                )
            if not currently_completed and not previously_completed:
                continue
            payload = json.loads(contexts_path.read_text(encoding="utf-8"))
            contexts = list(payload.get("extracted_contexts") or []) if isinstance(payload, dict) else list(payload or [])
            completed_at = task.completed_at or datetime.fromtimestamp(
                result_path.stat().st_mtime if previously_completed else contexts_path.stat().st_mtime
            )
            result = replace_sku_catalog_from_contexts(
                db, contexts, task_id=task_id, completed_at=completed_at
            )
            report["tasks"] += 1
            if previously_completed:
                report["recovered_reopened_tasks"] += 1
            for key in ("updated_skus", "skipped_skus", "parameters"):
                report[key] += result[key]
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            report["invalid"] += 1
    fill_report = _backfill_fill_catalog(db)
    for key in ("tasks", "updated_skus", "parameters", "invalid"):
        report[key] += fill_report[key]
    refresh_detail_category_reviews(db)
    invalidate_path_index(db, full=True)
    db.commit()
    schedule_path_index_rebuild()
    return report


def _resolve_catalog_rows(db: Session, rows: list[DetailSkuParameter]) -> list[dict[str, Any]]:
    category = effective_category_map(db).get(rows[0].sku) if rows else None
    lookup = active_mapping_map(db, category)
    resolved: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        match = lookup.get(row.source_path.casefold())
        standard_path = row.standard_path_override or (match[1] if match and match[0] == ACTION_MAP else "")
        if not standard_path:
            continue
        if standard_path.casefold() in seen:
            continue
        try:
            primary, secondary, name = parse_parameter_path(standard_path)
        except ValueError:
            continue
        seen.add(standard_path.casefold())
        resolved.append({
            "position": row.position,
            "source_path": row.source_path,
            "standard_path": standard_path,
            "primary": primary,
            "secondary": secondary,
            "name": name,
            "value": row.parameter_value or "",
            "source_task_id": row.source_task_id,
            "source_table_name": row.source_table_name or "",
            "source_file": row.source_file or "",
            "updated_at": row.source_completed_at.isoformat(),
        })
    aliases = source_names_by_path(db, (item["standard_path"] for item in resolved))
    for item in resolved:
        item["source_names"] = aliases.get(item["standard_path"], [])
    return resolved


def list_categories(db: Session) -> dict[str, Any]:
    return {"version": _state(db).version, **indexed_categories(db)}


def _normalize_query(value: str) -> str:
    return re.sub(r"\s+", "", str(value or "")).casefold()


def list_category_paths(
    db: Session,
    *,
    major: str,
    minor: str,
    level: str,
    primary: str = "",
    secondary: str = "",
    query: str = "",
) -> dict[str, Any]:
    return indexed_path_options(
        db,
        major=major,
        minor=minor,
        level=level,
        primary=primary,
        secondary=secondary,
        query=query,
    )


def search_skus(db: Session, query: str = "", limit: int = 20) -> dict[str, Any]:
    candidates = db.query(DetailSkuParameter.sku).distinct().order_by(DetailSkuParameter.sku).all()
    categories = effective_category_map(db)
    query_key = _normalize_query(query)
    items = []
    for (sku,) in candidates:
        if query_key and query_key not in _normalize_query(sku):
            continue
        category = categories.get(sku)
        items.append({
            "sku": sku,
            "major": category[0] if category else "",
            "minor": category[1] if category else "",
            "classified": category is not None,
        })
        if len(items) >= limit:
            break
    return {"items": items}


def sku_detail(db: Session, sku_value: str) -> dict[str, Any]:
    sku = normalize_sku(sku_value)
    rows = db.query(DetailSkuParameter).filter(
        DetailSkuParameter.sku == sku
    ).order_by(DetailSkuParameter.position).all()
    if not rows:
        raise ValueError("SKU 不存在或尚未完成字段审核")
    category = effective_category_map(db).get(sku)
    return {
        "sku": sku,
        "major": category[0] if category else "",
        "minor": category[1] if category else "",
        "classified": category is not None,
        "source_task_id": rows[0].source_task_id,
        "updated_at": rows[0].source_completed_at.isoformat(),
        "items": _resolve_catalog_rows(db, rows),
    }


def _recorded_directory(value: str, *, sku_directory: bool = False) -> str:
    """只接受记录中的原始目录，不从长图、表格等文件倒推目录。"""
    parsed = ImageLocationParser().parse(value)
    if not parsed.is_windows_path:
        return ""
    path = PureWindowsPath(parsed.location)
    if path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".xlsx", ".xls", ".csv", ".md", ".json", ".pdf"}:
        return ""
    return str(path) if sku_directory or not path.suffix else ""


def _task_sku_directories(task_id: str) -> dict[str, set[str]]:
    if not re.fullmatch(r"[\w-]+", task_id):
        return {}
    files = []
    for suffix in ("sku_contexts", "mapping_review_v5"):
        path = settings.TASKS_DIR / f"{task_id}_{suffix}.json"
        try:
            stat = path.stat()
        except OSError:
            continue
        files.append((path, stat.st_mtime_ns, stat.st_size))
    return _load_task_sku_directories(tuple(files))


@lru_cache(maxsize=128)
def _load_task_sku_directories(files: tuple[tuple[Path, int, int], ...]) -> dict[str, set[str]]:
    """只缓存目录解析结果；路径、修改时间或大小变化后自动重新读取。"""
    result: dict[str, set[str]] = defaultdict(set)
    for path, _mtime, _size in files:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        contexts = payload if isinstance(payload, list) else (
            payload.get("extracted_contexts") or payload.get("contexts") or []
        ) if isinstance(payload, dict) else []
        for context in contexts:
            if not isinstance(context, dict):
                continue
            sku = normalize_sku(context.get("sku"))
            image = context.get("image_result")
            image = image if isinstance(image, dict) else {}
            sku_directory = (context.get("processing_mode") or image.get("processing_mode")) == "sku"
            # 优先使用读取 SKU 时保存的电脑目录，绝不使用 long_image_path。
            directory = next((directory for value in (
                context.get("path"), context.get("original_path"), image.get("original_path"),
            ) if (directory := _recorded_directory(str(value or ""), sku_directory=sku_directory))), "")
            if sku and directory:
                result[sku].add(directory)
    return result


def original_parameter_sources(db: Session, *, standard_path: str, source_name: str) -> dict[str, Any]:
    parse_parameter_path(standard_path)
    if not source_name.strip():
        raise ValueError("原参数名称不能为空")

    def matches(path: str) -> bool:
        try:
            return parse_parameter_path(path)[2] == source_name
        except ValueError:
            return False

    members = db.query(SimilarityGroupMember).join(SimilarityGroup).filter(
        SimilarityGroup.target_path == standard_path,
        SimilarityGroup.status == ACTIVE,
        SimilarityGroup.action == ACTION_MAP,
        SimilarityGroupMember.status == ACTIVE,
        SimilarityGroupMember.is_canonical.is_(False),
    ).all()
    members = [member for member in members if matches(member.source_path)]
    source_paths = {member.source_path for member in members}
    rows = db.query(DetailSkuParameter).filter(or_(
        func.lower(DetailSkuParameter.source_path).in_([path.lower() for path in source_paths]),
        DetailSkuParameter.standard_path_override == standard_path,
    )).order_by(DetailSkuParameter.sku, DetailSkuParameter.position).all()
    rows = [row for row in rows if matches(row.source_path) and (
        not row.standard_path_override or row.standard_path_override == standard_path
    )]
    categories = effective_category_map(db)
    items: dict[str, dict[str, Any]] = {}
    task_directories: dict[str, dict[str, set[str]]] = {}
    provenance: set[str] = set()

    def add(sku: str, task_id: str, source_file: str, source_path: str, historical: bool):
        sku = normalize_sku(sku)
        if not sku:
            task = db.get(Task, task_id) if task_id else None
            origin = f"来源任务：{task.name if task else task_id}" if task_id else "历史字段映射，未记录来源任务"
            provenance.add(f"{origin}；原路径：{source_path}" + (f"；来源文件：{source_file}" if source_file else ""))
            return
        item = items.setdefault(sku, {
            "sku": sku, "category": " / ".join(categories.get(sku, ())),
            "directories": set(), "historical": True,
        })
        item["historical"] = item["historical"] and historical
        if task_id not in task_directories:
            snapshot_directories = db.info.get("source_directories")
            task_directories[task_id] = (
                snapshot_directories.get(task_id, {}) if snapshot_directories is not None
                else _task_sku_directories(task_id)
            )
        item["directories"].update(task_directories[task_id].get(sku, set()))
        directory = _recorded_directory(source_file)
        if directory:
            item["directories"].add(directory)

    for row in rows:
        add(row.sku, row.source_task_id, row.source_file or "", row.source_path, False)
    for member in members:
        add(member.first_sku or "", member.source_task_id or "", member.source_file or "", member.source_path, True)
    primary_titles: dict[str, set[str]] = defaultdict(set)
    if items:
        # 使用每个 SKU 的完整原路径，不能只看当前参数的匹配行或映射后的标题。
        for sku, path in db.query(DetailSkuParameter.sku, DetailSkuParameter.source_path).filter(
            DetailSkuParameter.sku.in_(items)
        ).distinct():
            try:
                primary, _secondary, _name = parse_parameter_path(path)
            except ValueError:
                primary = ""  # 不完整的记录不足以确认新版。
            primary_titles[sku].add(primary)
    for sku, item in items.items():
        item["is_new_version"] = primary_titles[sku] == {"技术参数", "接口说明"}
    return {
        "items": [{**item, "directories": sorted(item["directories"])} for _, item in sorted(items.items())],
        "total": len(items),
        "provenance": sorted(provenance),
        "message": "" if items else "该名称来自历史字段映射，未记录关联 SKU。" if provenance else "未找到仍然有效的来源记录。",
    }
