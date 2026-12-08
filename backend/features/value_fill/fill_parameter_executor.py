"""从飞书视图读取记录、提取参数并回填空白单元格。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import re
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from api.sse import publish_event
from components.lark_client import LarkApiError, LarkClient
from config import settings
from database import SessionLocal
from features.workflow.task_state_writer import write_step
from models.task import (
    ExtractionMethod,
    ImageExtractionEngine,
    OcrFailurePolicy,
    Parameter,
    ModelSettings,
    ModelStageSettings,
    TaskStatus,
)
from schemas.task import Task, TaskConfigSnapshot, TaskStep
from features.parameter_extraction.image_location_parser import ImageLocationParser
from features.parameter_extraction.image_processor import ImageProcessor, create_image_processor
from features.parameter_extraction.parameter_normalizer import (
    normalize_parameter_hierarchy,
    normalize_parameter_text,
    normalize_parameter_value,
)
from features.parameter_extraction.markdown_artifacts import build_markdown_artifact
from features.parameter_extraction.markdown_merge_service import parse_markdown
from features.parameter_extraction.image_markdown_extractor import ImageMarkdownExtractor
from features.parameter_extraction.ocr_extractor import OcrExtractionError
from features.parameter_extraction.parameter_extractor import (
    ExtractionOutput,
    ModelOutputError,
)
from features.shared.parameter_matcher import (
    cell_text,
    is_blank,
    normalize_sku,
    normalize_parameter_key,
    parameter_key,
    split_exact_parameters,
)
from features.shared.parameter_path import parse_parameter_path
from features.value_fill.fill_pending_service import (
    load_pending_fill,
    pending_fill_path,
    save_pending_fill,
)
from features.value_fill.fill_value_review_service import (
    approved_value_review_rows, create_value_review, load_value_review,
    value_review_path,
)
from features.field_review.mapping_review_v5_service import (
    field_action_key,
    load_mapping_review,
    mapping_category_scope,
    mapping_review_completed,
    prepare_mapping_review,
)
from features.field_review.similarity_group_service import (
    capture_first_category_rule_samples,
    capture_first_parameter_samples,
    resolve_parameters,
)


STEP_NAMES = {
    "read_records": "读取飞书记录",
    "image_process": "查找参数图",
    "extract": "提取与清洗参数",
    "review_mappings": "人工审核映射",
    "prepare_fields": "准备飞书字段",
    "review_values": "人工审核参数值",
    "apply_field_colors": "标记新增字段颜色",
    "fill_values": "匹配并回填",
    "fill_empty_values": "空值补全",
    "generate_fill_log": "生成填写日志",
}

TEXT_FIELD_TYPES = {"1", "text", "single_line_text", "multiline_text"}
VERIFY_TIMEOUT_SECONDS = 10.0
VERIFY_INITIAL_DELAY_SECONDS = 0.25
VERIFY_MAX_DELAY_SECONDS = 2.0
FIELD_VISIBILITY_TIMEOUT_SECONDS = 30.0
FIELD_VISIBILITY_POLL_SECONDS = 1.0


def _field_name(field: dict[str, Any]) -> str:
    return str(field.get("field_name") or field.get("name") or "").strip()


def _field_type(field: dict[str, Any]) -> str:
    return str(field.get("type") or field.get("field_type") or "").lower()


def _field_primary(field: dict[str, Any]) -> bool:
    return bool(
        field.get("is_primary")
        or field.get("is_primary_field")
        or field.get("primary")
    )


def _is_parameter_path_field(field_name: str) -> bool:
    """判断字段是否为完整的“一级.二级.参数名称”参数路径。"""
    try:
        return len(parse_parameter_path(field_name)) == 3
    except ValueError:
        return False


def _record_id(record: dict[str, Any]) -> str:
    return str(record.get("record_id") or record.get("id") or "")


def _record_fields(record: dict[str, Any]) -> dict[str, Any]:
    fields = record.get("fields") or record.get("record") or {}
    return fields if isinstance(fields, dict) else {}


def _clean_path(value: Any) -> str:
    """兼容旧调用方：只返回可供图片处理的 Windows 路径。"""
    result = ImageLocationParser().parse(value)
    return result.location if result.is_windows_path else ""


def _context_to_lark_image_row(context: dict[str, Any]) -> dict[str, Any]:
    """将填写记录转换为提取审核共用的 Lark 图片输入行。"""
    return {
        **{key: context[key] for key in ("base_token", "table_id", "record_id") if context.get(key)},
        "分类": context["table_name"],
        "sku": context["sku"],
        "详情图路径": context["path"],
        "_image_source": "lark",
        **({"_force_new_images": True} if context.get("force_new_images") else {}),
        **({"fill_source_task_id": context["fill_source_task_id"], "_fill_scope_fallback": True}
           if context.get("fill_source_task_id") else {}),
    }


async def _read_records_until_verified(
    client: LarkClient,
    base_token: str,
    table_id: str,
    *,
    view_id: str | None,
    expected_values: dict[str, dict[str, str]],
) -> tuple[dict[str, dict[str, Any]], Exception | None]:
    """在飞书写入的最终一致性窗口内，带抖动重试读取目标单元格。"""
    deadline = time.monotonic() + VERIFY_TIMEOUT_SECONDS
    delay = VERIFY_INITIAL_DELAY_SECONDS
    last_error: Exception | None = None
    latest: dict[str, dict[str, Any]] = {}

    while True:
        try:
            records = client.list_records(
                base_token,
                table_id,
                view_id=view_id,
            )
            latest = {_record_id(item): _record_fields(item) for item in records}
            if all(
                cell_text(latest.get(record_id, {}).get(field_name)) == value
                for record_id, fields in expected_values.items()
                for field_name, value in fields.items()
            ):
                return latest, None
            last_error = None
        except Exception as error:
            last_error = error

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return latest, last_error

        # 随机抖动避免多个任务在同一时刻集中回读，且总等待不超过 10 秒。
        wait_seconds = min(
            remaining,
            random.uniform(delay * 0.5, delay),
        )
        await asyncio.sleep(wait_seconds)
        delay = min(delay * 2, VERIFY_MAX_DELAY_SECONDS)


def _safe_filename(value: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip(" .")
    return cleaned or "填写参数任务"


def _normalize_parameters(parameters: list[Parameter]) -> list[Parameter]:
    """复用 Merger 文本规则清洗填写任务的参数路径和值。"""
    return [
        Parameter(
            一级=normalize_parameter_hierarchy("一级", parameter.一级),
            二级=normalize_parameter_hierarchy("二级", parameter.二级),
            三级=(
                normalize_parameter_text(parameter.三级)
                if parameter.三级 is not None
                else None
            ),
            参数名称=normalize_parameter_text(parameter.参数名称),
            参数值=normalize_parameter_value(parameter.参数值),
            是否新增=parameter.是否新增,
            人工保留=parameter.人工保留,
        )
        for parameter in parameters
    ]


class FillParameterExecutor:
    """填写参数任务执行器。"""

    def __init__(self, task_id: str):
        self.task_id = task_id
        self._session_factory = SessionLocal
        self.db = SessionLocal()
        self.db.expire_on_commit = False
        self.task: Task | None = None
        self.snapshot: TaskConfigSnapshot | None = None
        self.model_settings = ModelSettings()
        self.audit_rows: list[dict[str, Any]] = []
        self.empty_fallback_rows: list[dict[str, Any]] = []
        self.image_parameter_records: list[dict[str, Any]] = []
        self.summary: dict[str, Any] = {
            "records_total": 0,
            "records_processed": 0,
            "exact_writes": 0,
            "global_mapping_writes": 0,
            "llm_writes": 0,
            "empty_fallback_writes": 0,
            "empty_fallback_skus": 0,
            "image_parameters_total": 0,
            "image_parameters_filled": 0,
            "image_parameters_unfilled": 0,
            "resume_markdown_count": 0,
            "resume_source_task_id": "",
            "resume_start_sku": "",
            "rerun_source_task_id": "",
            "rerun_skus": [],
            "rerun_requested_sku_count": 0,
            "rerun_matched_sku_count": 0,
            "rerun_mode": "automatic",
            "manual_image_count": 0,
            "fields_created": 0,
            "fields_reused": 0,
            "fields_skipped": 0,
            "field_results": [],
            "low_confidence": 0,
            "skipped": 0,
            "errors": 0,
        }

    def _create_image_processor(
        self,
        locator_ocr_concurrency: int = 3,
    ) -> ImageProcessor:
        """使用与提取审核一致的图片处理配置。"""
        if not self.task:
            raise RuntimeError("任务尚未加载")
        return create_image_processor(
            sku_image_mode=self.task.sku_image_mode,
            lark_image_mode=self.task.lark_image_mode,
            locator_ocr_concurrency=locator_ocr_concurrency,
        )

    def _process_lark_context_images(
        self,
        processor: ImageProcessor,
        contexts: list[dict[str, Any]],
        manual_image_selection: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """按提取审核的标准输入链批量处理填写记录图片。"""
        if manual_image_selection:
            records = manual_image_selection.get("records")
            if records is not None:
                if not isinstance(records, dict) or set(records) != {c["record_id"] for c in contexts}:
                    raise RuntimeError("手动选图记录与当前可处理记录不一致，请重新选图")
                results = []
                for context in contexts:
                    choice = records[context["record_id"]]
                    if (normalize_sku(choice.get("sku")) != context["sku"]
                            or not isinstance(choice.get("image_paths"), list) or not choice["image_paths"]):
                        raise RuntimeError("手动选图配置与当前记录不一致")
                    results.append(processor.process_selected_images(str(context["path"]), choice["image_paths"],
                        category=str(context.get("table_name") or "未分类")))
                return results
            selected_sku = normalize_sku(manual_image_selection.get("sku"))
            selected_paths = manual_image_selection.get("image_paths")
            if not selected_sku or not isinstance(selected_paths, list) or not selected_paths:
                raise RuntimeError("手动选图重跑配置无效")
            results: list[dict[str, Any]] = []
            for context in contexts:
                if normalize_sku(context.get("sku")) == selected_sku:
                    results.append(processor.process_selected_images(
                        str(context["path"]),
                        [str(path) for path in selected_paths],
                        category=str(context.get("table_name") or "未分类"),
                    ))
                else:
                    results.extend(processor.process_sku_list([_context_to_lark_image_row(context)]))
            return results
        return processor.process_sku_list(
            [_context_to_lark_image_row(context) for context in contexts],
            activity_callback=lambda activity: self._emit_activity({
                "step": "image_process",
                **activity,
            }),
        )

    def _load_resume_markdown_contexts(
        self,
        contexts: list[dict[str, Any]],
        resume_config: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """把续跑子任务保存的 Markdown 绑定到当前飞书记录。"""
        artifact_dir = Path(str(resume_config.get("artifact_dir") or "")).resolve()
        entries = resume_config.get("entries")
        if not artifact_dir.is_dir() or not isinstance(entries, list) or not entries:
            raise RuntimeError("续跑 Markdown 产物不存在或配置无效")

        selected: list[dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise RuntimeError("续跑 Markdown 条目格式无效")
            sku = normalize_sku(entry.get("sku"))
            category = str(entry.get("category") or "").strip()
            markdown_file = Path(str(entry.get("markdown_file") or "")).name
            sku_candidates = [
                context for context in contexts
                if context["sku"] == sku and context["table_name"] == category
            ]
            match_method = "sku"
            if len(sku_candidates) == 1:
                candidates = sku_candidates
            elif not sku_candidates:
                # 旧 Markdown 产物只带图片名。少数参数图以产品型号命名，
                # 不能把型号误当作飞书的“商品编号”；仅允许通过型号字段唯一回退。
                model_candidates = [
                    context for context in contexts
                    if context["table_name"] == category
                    and normalize_sku((context.get("fields") or {}).get("型号")) == sku
                ]
                if len(model_candidates) == 1:
                    candidates = model_candidates
                    match_method = "model"
                else:
                    raise RuntimeError(
                        "续跑 Markdown 无法唯一对应当前飞书记录："
                        f"{category} / {sku}（商品编号匹配 0 条，型号匹配 {len(model_candidates)} 条）"
                    )
            else:
                raise RuntimeError(
                    "续跑 Markdown 无法唯一对应当前飞书记录："
                    f"{category} / {sku}（商品编号匹配 {len(sku_candidates)} 条）"
                )
            markdown_path = (artifact_dir / markdown_file).resolve()
            if (
                not markdown_file
                or not markdown_path.is_relative_to(artifact_dir)
                or not markdown_path.is_file()
            ):
                raise RuntimeError(f"续跑 Markdown 文件不存在或路径不安全：{markdown_file}")
            markdown = markdown_path.read_text(encoding="utf-8").strip()
            try:
                parameters = parse_markdown(markdown, source_label=f"续跑 Markdown {markdown_file}")
            except ValueError as error:
                raise RuntimeError(str(error)) from error
            context = candidates[0]
            context["parameters"] = parameters
            context["extraction_result"] = {
                "status": "completed",
                "parameters": [item.model_dump() for item in parameters],
                "markdown": markdown,
                "resume_markdown_file": markdown_file,
                "resume_match_method": match_method,
            }
            selected.append(context)

        self.summary["records_processed"] = len(selected)
        self.summary["resume_markdown_count"] = len(selected)
        self.summary["resume_source_task_id"] = str(
            resume_config.get("source_task_id") or ""
        )
        self.summary["resume_start_sku"] = str(resume_config.get("start_sku") or "")
        return selected

    def _step(
        self,
        step: str,
        status: str,
        progress: float = 0,
        message: str = "",
        error: str | None = None,
    ) -> None:
        # 先提交调用方修改的任务属性并归还连接，再等待单写线程确认进度落库。
        self.db.commit()
        write_step(self._session_factory, self.task_id, step, status, progress, message, error)
        event = {
            "running": "step_start" if progress == 0 else "step_progress",
            "completed": "step_complete",
            "failed": "step_error",
        }.get(status, "step_progress")
        publish_event(
            self.task_id,
            {
                "event": event,
                "data": {
                    "step": step,
                    "step_name": STEP_NAMES.get(step, step),
                    "status": status,
                    "progress": progress,
                    "message": message,
                    "error": error,
                },
            },
        )

    def _emit(self, step: str, message: str) -> None:
        publish_event(
            self.task_id,
            {
                "event": "log",
                "data": {"step": STEP_NAMES.get(step, step), "message": message},
            },
        )

    def _emit_activity(self, data: dict[str, Any]) -> None:
        publish_event(self.task_id, {"event": "activity", "data": data})

    def _audit(self, **values: Any) -> dict[str, Any]:
        row = {
            "status": values.pop("status", "skipped"),
            "method": values.pop("method", "system"),
            "table_id": values.pop("table_id", ""),
            "table_name": values.pop("table_name", ""),
            "view_name": values.pop("view_name", ""),
            "record_id": values.pop("record_id", ""),
            "sku": values.pop("sku", ""),
            "path": values.pop("path", ""),
            "source_key": values.pop("source_key", ""),
            "source_ids": values.pop("source_ids", ""),
            "level_1": values.pop("level_1", ""),
            "level_2": values.pop("level_2", ""),
            "parameter_name": values.pop("parameter_name", ""),
            "parameter_value": values.pop("parameter_value", ""),
            "target_field": values.pop("target_field", ""),
            "old_value": values.pop("old_value", ""),
            "mapping_level": values.pop("mapping_level", ""),
            "reason": values.pop("reason", ""),
            "confidence": values.pop("confidence", None),
            "write_result": values.pop("write_result", ""),
            "error_code": values.pop("error_code", ""),
            "finish_reason": values.pop("finish_reason", ""),
            "response_length": values.pop("response_length", None),
            "last_chunk_metadata": values.pop("last_chunk_metadata", ""),
            "response_tail": values.pop("response_tail", ""),
        }
        self.audit_rows.append(row)
        return row

    async def _extract_contexts(
        self,
        extractor: Any,
        processable: list[dict[str, Any]],
        image_concurrency: int,
        extraction_method: ExtractionMethod = ExtractionMethod.DIRECT_JSON,
        strict_ocr: bool = False,
        report_progress: bool = True,
    ) -> list[dict[str, Any]]:
        """并发提取可处理记录；单条失败只写审计日志。"""
        from features.parameter_extraction.source_originals import find_original_markdown, find_original, _record_path
        cached, pending, invalid = [], [], []
        for context in processable:
            try:
                if context.get("fill_source_task_id") and not context.get("force_new_images"):
                    identity = {**context, "image_path": context["path"]}
                    markdown = find_original_markdown(identity)
                    if markdown:
                        original = find_original(identity)
                        copied = Path((context.get("image_result") or {}).get("long_image_path") or "")
                        if (not original or not copied.is_file() or
                                hashlib.sha256(original.read_bytes()).digest() != hashlib.sha256(copied.read_bytes()).digest()):
                            raise RuntimeError("最新Markdown与当前拼接图不成对，请重新选图")
                        parameters = parse_markdown(markdown, source_label="填写任务链最新Markdown")
                        if not parameters:
                            raise RuntimeError("填写任务链最新Markdown没有有效参数")
                        context["extraction_result"] = {"status": "completed", "markdown": markdown,
                            "parameters": [item.model_dump() for item in parameters], "actual_engine": "existing_markdown"}
                        context["parameters"] = parameters
                        cached.append(context)
                        continue
                    if _record_path(identity).is_file():
                        raise RuntimeError("填写任务链最新Markdown失效，请修复产物或重新选图")
            except (ValueError, OSError, RuntimeError) as error:
                context["extraction_result"] = {"status": "failed", "error": str(error)}
                self._audit(**context, status="error", error_code="LATEST_ARTIFACT_INVALID", reason=str(error))
                invalid.append(context)
                continue
            pending.append(context)
        if cached or invalid:
            self.summary["records_processed"] += len(cached)
            extracted = await self._extract_contexts(extractor, pending, image_concurrency, extraction_method,
                                                      strict_ocr, report_progress) if pending else []
            return [context for context in processable if context in cached or context in extracted]
        extracted: list[dict[str, Any]] = []
        total = max(len(processable), 1)
        targets = [
            (
                str(context["image_result"]["long_image_path"]),
                str(context["table_name"]),
            )
            for context in processable
        ]
        extract_kwargs: dict[str, Any] = {
            "max_concurrency": image_concurrency,
            "return_exceptions": True,
        }
        prompt_signatures: list[str | None] = [None] * len(processable)
        if callable(getattr(extractor, "prompt_signature", None)):
            category_scopes = [mapping_category_scope(self.db, context) for context in processable]
            extract_kwargs["category_scopes"] = category_scopes
            prompt_signatures = [
                extractor.prompt_signature(category, scope)
                for (_, category), scope in zip(targets, category_scopes, strict=True)
            ]
        if extraction_method == ExtractionMethod.MARKDOWN:
            extract_kwargs["include_raw"] = True

        # 范围查询完就归还连接，模型等待期间不占用数据库连接池。
        if hasattr(self, "db"):
            self.db.rollback()

        async def on_progress(index: int, count: int, event: str, detail: str) -> None:
            if not (event.startswith("llm_request_") or event.startswith("ocr_")):
                return
            kind = "llm" if event.startswith("llm_request_") else "ocr"
            phase = event.removeprefix("llm_request_").removeprefix("ocr_")
            self._emit_activity({
                "kind": kind,
                "scope": "parameter_extraction",
                "phase": phase,
                "step": "extract",
                "image_name": Path(targets[index][0]).name,
                "current": index + 1,
                "total": count,
                "sku": processable[index].get("sku", ""),
                "category": processable[index].get("table_name", ""),
                "message": detail,
            })

        extract_kwargs["on_progress"] = on_progress
        results = await extractor.extract_many(targets, **extract_kwargs)
        for index, (context, result) in enumerate(
            zip(processable, results, strict=True),
            start=1,
        ):
            if isinstance(result, BaseException):
                if strict_ocr and isinstance(result, OcrExtractionError):
                    raise result
                context["extraction_result"] = {
                    "status": "failed",
                    "error": str(result),
                }
                diagnostics: dict[str, Any] = {}
                if isinstance(result, ModelOutputError):
                    output = result.diagnostics
                    diagnostics = {
                        "finish_reason": output.finish_reason,
                        "response_length": output.response_length,
                        "last_chunk_metadata": json.dumps(
                            output.last_chunk_metadata or {},
                            ensure_ascii=False,
                            default=str,
                        ),
                        "response_tail": output.response_tail,
                    }
                self._audit(
                    **context,
                    **diagnostics,
                    status="error",
                    error_code="EXTRACT_FAILED",
                    reason=str(result),
                )
            else:
                if isinstance(result, ExtractionOutput):
                    raw_parameters = result.parameters
                    raw_markdown = result.markdown
                    extraction_metadata = {
                        "requested_engine": result.requested_engine,
                        "actual_engine": result.actual_engine,
                        "fallback_reason": result.fallback_reason,
                        "diagnostics": result.diagnostics,
                        "diagnostic_files": result.diagnostic_files,
                    }
                else:
                    raw_parameters = result
                    raw_markdown = None
                    extraction_metadata = {
                        "requested_engine": "ai",
                        "actual_engine": "ai",
                    }
                parameters = _normalize_parameters(raw_parameters)
                context["extraction_result"] = {
                    "status": "completed",
                    "parameters": [item.model_dump() for item in parameters],
                    **extraction_metadata,
                }
                if prompt_signatures[index - 1] is not None:
                    context["extraction_result"]["prompt_signature"] = prompt_signatures[index - 1]
                if extraction_method == ExtractionMethod.MARKDOWN:
                    context["extraction_result"]["markdown"] = (
                        raw_markdown if isinstance(raw_markdown, str) else ""
                    )
                context["parameters"] = parameters
                if parameters:
                    extracted.append(context)
                    self.summary["records_processed"] += 1
                else:
                    self._audit(
                        **context,
                        status="skipped",
                        error_code="NO_PARAMETERS",
                        reason="大模型未提取到有效参数",
                    )
            if report_progress:
                self._step(
                    "extract", "running", index / total * 100,
                    f"已提取 {index}/{len(processable)}",
                )
        return extracted

    async def run(self) -> None:
        try:
            self.task = self.db.query(Task).filter(Task.id == self.task_id).first()
            self.snapshot = self.db.query(TaskConfigSnapshot).filter(
                TaskConfigSnapshot.task_id == self.task_id
            ).first()
            if not self.task or not self.snapshot:
                return
            config = json.loads(self.snapshot.config_json or "{}")
            raw_model_settings = config.get("model_settings")
            self.model_settings = (
                ModelSettings.model_validate(raw_model_settings)
                if isinstance(raw_model_settings, dict)
                else ModelSettings.from_legacy(model=self.task.model)
            )
            fill_config = config.get("fill_config") or {}
            self.overwrite_existing_values = bool(
                fill_config.get("overwrite_existing_values", True)
            )
            extraction_method = ExtractionMethod(
                config.get("extraction_method", ExtractionMethod.DIRECT_JSON.value)
            )
            if extraction_method != ExtractionMethod.MARKDOWN:
                raise RuntimeError("填写参数仅支持 Markdown 中转提取")
            image_extraction_engine = ImageExtractionEngine(
                config.get("image_extraction_engine", ImageExtractionEngine.AI.value)
            )
            ocr_failure_policy = OcrFailurePolicy(
                config.get("ocr_failure_policy", OcrFailurePolicy.STRICT.value)
            )
            threshold = float(
                config.get("confidence_threshold", settings.CONFIDENCE_THRESHOLD)
            )
            image_concurrency = max(
                1,
                min(
                    int(config.get("image_concurrency", 3)),
                    settings.LLM_MAX_CONCURRENCY,
                ),
            )
            locator_ocr_concurrency = max(
                1,
                min(
                    int(config.get("locator_ocr_concurrency", 3)),
                    settings.LOCATOR_OCR_MAX_CONCURRENCY,
                ),
            )

            client = LarkClient()
            resolved = client.resolve_url(self.task.lark_url or "")
            base_token = resolved.get("base_token") or resolved.get("app_token")
            if not base_token:
                raise RuntimeError("无法从飞书 URL 解析 Base token")

            # 参数值审核确认后从持久化的已准备上下文继续，绝不重新找图或调用模型。
            if pending_fill_path(self.task_id).is_file() and value_review_path(self.task_id).is_file():
                value_payload = load_value_review(self.task_id)
                if value_payload.get("status") != "completed":
                    self.task.status = TaskStatus.AWAITING_REVIEW.value
                    self.task.updated_at = datetime.now()
                    self._step("review_values", "awaiting_review", 0, "等待参数值差异审核")
                    self.db.commit()
                    return
                pending = load_pending_fill(self.task_id)
                self.audit_rows = list(pending.get("audit_rows") or [])
                self.summary.update(pending.get("summary") or {})
                contexts = list(pending["contexts"])
                self._step("review_values", "completed", 100, "参数值审核已确认")
                self._step("fill_values", "running", 0, "按参数值审核结果写入飞书")
                await self._write_approved_value_review(client, str(base_token), contexts)
                await self._finish_fill(
                    client, str(base_token), contexts, threshold, fill_config,
                    markdown_artifact_available=bool(pending.get("markdown_artifact_available")),
                    run_empty_fallback=False,
                )
                return

            if (
                pending_fill_path(self.task_id).is_file()
                and mapping_review_completed(self.task_id)
            ):
                pending = load_pending_fill(self.task_id)
                self.audit_rows = list(pending.get("audit_rows") or [])
                self.summary.update(pending.get("summary") or {})
                contexts = list(pending["contexts"])
                review_payload = load_mapping_review(self.task_id)
                mapping_snapshot = review_payload.get("mapping_snapshot")
                field_actions = (review_payload.get("draft") or {}).get("field_actions") or {}
                resolved_contexts: list[dict[str, Any]] = []
                for context in contexts:
                    resolution = resolve_parameters(
                        self.db,
                        context.get("parameters") or [],
                        context=f"{context.get('table_name') or ''} / {context.get('sku') or ''}",
                        snapshot=mapping_snapshot if isinstance(mapping_snapshot, dict) else None,
                        category_scope=mapping_category_scope(self.db, context),
                        sku=str(context.get("value_override_key") or context.get("sku") or ""),
                    )
                    if resolution.new_paths or resolution.collisions:
                        # 当前审核可能把本轮新路径一次性加入多个相似组。只有这些
                        # 映射实际生效后，才会显现同一 SKU 内的目标碰撞；此时必须
                        # 回到审核工作台补充优先级，不能将任务直接标记为失败。
                        review_payload, _ = prepare_mapping_review(
                            self.db,
                            task_id=self.task_id,
                            phase="fill_prewrite",
                            contexts=contexts,
                            reuse_completed=False,
                        )
                        self.task.status = TaskStatus.AWAITING_REVIEW.value
                        self.task.updated_at = datetime.now()
                        self._step(
                            "review_mappings",
                            "awaiting_review",
                            0,
                            "映射生效后发现目标碰撞，请在映射工作台设置优先级",
                        )
                        self._step("prepare_fields", "pending", 0, "等待映射优先级审核")
                        self._step("fill_values", "pending", 0, "等待映射优先级审核")
                        self.db.commit()
                        publish_event(
                            self.task_id,
                            {
                                "event": "task_waiting_review",
                                "data": {
                                    "message": "映射生效后发现目标碰撞，请完成优先级审核",
                                    "new_paths": len(review_payload.get("new_paths") or []),
                                    "collisions": len(review_payload.get("collisions") or []),
                                },
                            },
                        )
                        return
                    context["v5_mapping_decisions"] = resolution.decisions
                    context["parameters"] = resolution.parameters
                    resolved_contexts.append(context)
                self._capture_mapping_samples(resolved_contexts)
                self._step("review_mappings", "completed", 100, "映射审核通过")
                self._step("prepare_fields", "running", 0, "开始校验并准备飞书字段")
                contexts = self._prepare_fields(
                    client,
                    str(base_token),
                    resolved_contexts,
                    field_actions,
                )
                self._step("prepare_fields", "completed", 100, "全部目标字段已准备完成")
                if config.get("value_review_required"):
                    self._pause_for_value_review(
                        contexts,
                        list((config.get("rerun_by_skus") or {}).get("skus") or []),
                        markdown_artifact_available=bool(pending.get("markdown_artifact_available")),
                    )
                    return
                self._step("fill_values", "running", 0, "按人工审核映射重新计算写入方案")
                await self._match_and_write(
                    client,
                    str(base_token),
                    contexts,
                    self.model_settings.field_mapping,
                    threshold,
                )
                await self._finish_fill(
                    client,
                    str(base_token),
                    contexts,
                    threshold,
                    fill_config,
                    markdown_artifact_available=bool(
                        pending.get("markdown_artifact_available")
                    ),
                )
                return

            resume_config = config.get("resume_from_markdown")
            if resume_config is not None and not isinstance(resume_config, dict):
                raise RuntimeError("续跑配置格式无效")
            rerun_config = config.get("rerun_by_skus")
            if rerun_config is not None and not isinstance(rerun_config, dict):
                raise RuntimeError("按 SKU 重跑配置格式无效")
            if resume_config is not None and rerun_config is not None:
                raise RuntimeError("Markdown 续跑与按 SKU 重跑不能同时启用")
            rerun_skus: list[str] | None = None
            rerun_record_ids: list[str] | None = None
            manual_image_selection: dict[str, Any] | None = None
            if rerun_config is not None:
                raw_skus = rerun_config.get("skus")
                if not isinstance(raw_skus, list):
                    raise RuntimeError("按 SKU 重跑配置缺少 SKU 列表")
                rerun_skus = []
                seen_rerun_skus: set[str] = set()
                for value in raw_skus:
                    sku = normalize_sku(value)
                    if sku and sku not in seen_rerun_skus:
                        seen_rerun_skus.add(sku)
                        rerun_skus.append(sku)
                if not rerun_skus:
                    raise RuntimeError("按 SKU 重跑配置没有有效 SKU")
                self.summary["rerun_source_task_id"] = str(
                    rerun_config.get("source_task_id") or ""
                )
                self.summary["rerun_skus"] = rerun_skus
                self.summary["rerun_requested_sku_count"] = len(rerun_skus)
                if "record_ids" in rerun_config:
                    raw_ids = rerun_config["record_ids"]
                    if not isinstance(raw_ids, list) or not raw_ids or any(not isinstance(i, str) or not i for i in raw_ids):
                        raise RuntimeError("重填记录ID列表无效")
                    rerun_record_ids = list(dict.fromkeys(raw_ids))
                raw_manual_selection = rerun_config.get("manual_image_selection")
                if raw_manual_selection is not None:
                    if not isinstance(raw_manual_selection, dict):
                        raise RuntimeError("手动选图重跑配置无效")
                    selected_sku = normalize_sku(raw_manual_selection.get("sku"))
                    selected_paths = raw_manual_selection.get("image_paths")
                    records = raw_manual_selection.get("records")
                    if records is not None:
                        if not isinstance(records, dict) or set(records) != set(rerun_record_ids or []):
                            raise RuntimeError("手动选图记录列表与重填范围不一致")
                        if any(not isinstance(item, dict) or not isinstance(item.get("image_paths"), list)
                               or not item["image_paths"] for item in records.values()):
                            raise RuntimeError("请为所有重填记录选择图片")
                    elif (
                        len(rerun_skus) != 1
                        or selected_sku != rerun_skus[0]
                        or not isinstance(selected_paths, list)
                        or not selected_paths
                    ):
                        raise RuntimeError("手动选图重跑配置与目标 SKU 不一致")
                    manual_image_selection = raw_manual_selection
                    self.summary["rerun_mode"] = "manual_image_selection"
                    self.summary["manual_image_count"] = sum(len(item["image_paths"]) for item in records.values()) if records is not None else len(selected_paths)
            contexts = self._read_contexts(
                client,
                str(base_token),
                fill_config,
                require_image_path=resume_config is None,
                target_skus=rerun_skus,
                **({"target_record_ids": rerun_record_ids} if rerun_record_ids else {}),
            )
            if rerun_config:
                for context in contexts:
                    context["force_new_images"] = True
            elif getattr(self.snapshot, "task_type", "") == "fill_parameters":
                from features.workflow.fill_artifact_service import fill_task_root
                root = fill_task_root(self.db, self.task_id)
                for context in contexts:
                    context["fill_source_task_id"] = root
            self._step(
                "read_records",
                "completed",
                100,
                f"读取完成，共 {self.summary['records_total']} 条记录，{len(contexts)} 条可处理",
            )

            processable: list[dict[str, Any]] = []
            markdown_artifact: Path | None = None
            if resume_config is not None:
                self._step("image_process", "completed", 100, "续跑模式：复用已保存的图片 Markdown，跳过找图")
                self._step("extract", "running", 0, "续跑模式：加载已保存的图片 Markdown")
                extracted = self._load_resume_markdown_contexts(contexts, resume_config)
                self._step("extract", "completed", 100, f"已复用 {len(extracted)} 份图片 Markdown")
            else:
                self._step(
                    "image_process",
                    "running",
                    0,
                    "开始拼接人工选择的参数图" if manual_image_selection else "开始查找参数图",
                )
                processor = self._create_image_processor(locator_ocr_concurrency)
                total = max(len(contexts), 1)
                image_results = self._process_lark_context_images(
                    processor,
                    contexts,
                    manual_image_selection=manual_image_selection,
                )
                for index, (context, image_result) in enumerate(
                    zip(contexts, image_results, strict=True), start=1
                ):
                    try:
                        context["image_result"] = image_result
                        if image_result.get("long_image_path"):
                            processable.append(context)
                        else:
                            self._audit(
                                **context,
                                status="skipped",
                                error_code="IMAGE_UNAVAILABLE",
                                reason=image_result.get("error") or "未找到符合条件的参数图",
                            )
                    except Exception as error:
                        self._audit(
                            **context,
                            status="error",
                            error_code="IMAGE_PROCESS_FAILED",
                            reason=str(error),
                        )
                    self._step(
                        "image_process",
                        "running",
                        index / total * 100,
                        f"已处理图片 {index}/{len(contexts)}",
                    )
                self._step(
                    "image_process",
                    "completed",
                    100,
                    f"找到 {len(processable)} 条记录的参数图",
                )
                self._step(
                    "extract",
                    "running",
                    0,
                    f"开始并发提取参数，最大并发数 {image_concurrency}",
                )
                image_settings = self.model_settings.image_extraction
                extractor = ImageMarkdownExtractor(
                    task_id=self.task_id,
                    model=image_settings.model,
                    thinking_enabled=image_settings.thinking_enabled,
                    temperature=image_settings.temperature,
                    engine=image_extraction_engine,
                    failure_policy=ocr_failure_policy,
                )
                extracted = await self._extract_contexts(
                    extractor,
                    processable,
                    image_concurrency,
                    extraction_method,
                    strict_ocr=(
                        image_extraction_engine == ImageExtractionEngine.OCR
                        and ocr_failure_policy == OcrFailurePolicy.STRICT
                    ),
                )
            fill_ready: list[dict[str, Any]] = []
            for context in extracted:
                try:
                    image_markdown = str(
                        (context.get("extraction_result") or {}).get("markdown") or ""
                    ).strip()
                    if not image_markdown:
                        raise ValueError("当前图片缺少 Markdown 提取结果")
                    # 图片 Markdown 已由统一 AI/OCR 提取器严格解析为参数；
                    # V5 标准组负责路径统一，填写阶段不再依赖审核表参考值。
                    fill_ready.append(context)
                except Exception as error:
                    self._audit(
                        **context,
                        status="skipped",
                        error_code="IMAGE_MARKDOWN_PREPARE_FAILED",
                        reason=str(error),
                        write_result="未进入 Qwen 字段匹配",
                    )
            extracted = fill_ready
            if resume_config is None and extraction_method == ExtractionMethod.MARKDOWN:
                extraction_targets = [
                    (
                        str(context["image_result"]["long_image_path"]),
                        str(context["table_name"]),
                    )
                    for context in processable
                ]
                extraction_results = {
                    str(index): {
                        **context.get("extraction_result", {
                            "status": "failed",
                            "error": "缺少提取结果",
                        }),
                        "sku": context.get("sku") or "",
                        "record_id": context.get("record_id") or "",
                        "table_id": context.get("table_id") or "",
                    }
                    for index, context in enumerate(processable)
                }
                markdown_artifact = build_markdown_artifact(
                    self.task_id,
                    extraction_targets,
                    extraction_results,
                    allow_failed=True,
                )
            self._step(
                "extract",
                "completed",
                100,
                f"{len(extracted)} 条记录提取到有效参数",
            )

            review_payload, resolved_extracted = prepare_mapping_review(
                self.db,
                task_id=self.task_id,
                phase="fill_prewrite",
                contexts=extracted,
            )
            needs_review = bool(
                review_payload.get("new_paths")
                or review_payload.get("collisions")
                or review_payload.get("missing_targets")
            )
            if needs_review:
                save_pending_fill(
                    self.task_id,
                    contexts=extracted,
                    audit_rows=self.audit_rows,
                    summary=self.summary,
                    markdown_artifact_available=bool(markdown_artifact and markdown_artifact.is_file()),
                )
                result_path = settings.TASKS_DIR / f"{self.task_id}_result.json"
                result_path.write_text(json.dumps({
                    "fill_summary": self.summary,
                    "markdown_artifact_available": bool(markdown_artifact and markdown_artifact.is_file()),
                    "mapping_review_required": True,
                    "mapping_review_phase": "fill_prewrite",
                }, ensure_ascii=False, indent=2), encoding="utf-8")
                self.task.result_file = str(result_path)
                self.task.status = "awaiting_review"
                self.task.updated_at = datetime.now()
                self._step("prepare_fields", "pending", 0, "等待映射与字段方案确认")
                self._step("fill_values", "pending", 0, "字段准备完成后才会开始填写")
                self._step("review_mappings", "awaiting_review", 0, "请在映射工作台完成新路径分组")
                self.db.commit()
                publish_event(self.task_id, {
                    "event": "task_awaiting_review",
                    "data": {"message": "发现新原路径、目标碰撞或缺失字段，请完成映射审核"},
                })
                return

            extracted = resolved_extracted
            self._capture_mapping_samples(extracted)
            self._step("review_mappings", "completed", 100, "全局映射已确定，无需人工审核")
            self._step("prepare_fields", "running", 0, "开始校验飞书目标字段")
            extracted = self._prepare_fields(client, str(base_token), extracted, {})
            self._step("prepare_fields", "completed", 100, "全部目标字段已准备完成")
            if config.get("value_review_required"):
                self._pause_for_value_review(
                    extracted,
                    rerun_skus or [],
                    markdown_artifact_available=bool(markdown_artifact and markdown_artifact.is_file()),
                )
                return
            self._step(
                "fill_values",
                "running",
                0,
                (
                    "开始匹配并覆盖已有参数值"
                    if self.overwrite_existing_values
                    else "开始匹配并回填空白字段"
                ),
            )
            await self._match_and_write(
                client,
                str(base_token),
                extracted,
                self.model_settings.field_mapping,
                threshold,
            )

            await self._finish_fill(
                client,
                str(base_token),
                extracted,
                threshold,
                fill_config,
                markdown_artifact_available=bool(
                    markdown_artifact and markdown_artifact.is_file()
                ),
            )
        except Exception as error:
            self.db.rollback()
            if self.task:
                current = self.db.query(TaskStep).filter(
                    TaskStep.task_id == self.task_id,
                    TaskStep.status == "running",
                ).first()
                failed_step = current.step if current else "read_records"
                self._step(failed_step, "failed", error=str(error), message=str(error))
                self.task.status = "failed"
                self.task.updated_at = datetime.now()
                if self.snapshot:
                    self.snapshot.summary_json = json.dumps(self.summary, ensure_ascii=False)
                self.db.commit()
            publish_event(
                self.task_id,
                {"event": "task_error", "data": {"error": str(error)}},
            )
        finally:
            self.db.close()

    def _pause_for_value_review(
        self,
        contexts: list[dict[str, Any]],
        requested_skus: list[str],
        *,
        markdown_artifact_available: bool,
    ) -> None:
        """持久化全部提取结果并暂停；确认前不产生任何参数值副作用。"""
        save_pending_fill(
            self.task_id,
            contexts=contexts,
            audit_rows=self.audit_rows,
            summary=self.summary,
            markdown_artifact_available=markdown_artifact_available,
        )
        created_fields_by_table: dict[str, list[str]] = {}
        for result in self.summary.get("field_results") or []:
            if result.get("status") == "created":
                created_fields_by_table.setdefault(str(result["table_id"]), []).append(result["target_path"])
        payload = create_value_review(
            self.task_id, contexts, self.audit_rows, requested_skus,
            created_fields_by_table=created_fields_by_table,
        )
        result_path = settings.TASKS_DIR / f"{self.task_id}_result.json"
        result_path.write_text(json.dumps({
            "fill_summary": self.summary,
            "markdown_artifact_available": markdown_artifact_available,
            "mapping_review_required": False,
            "value_review_required": True,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        self.task.result_file = str(result_path)
        self.task.status = TaskStatus.AWAITING_REVIEW.value
        self.task.updated_at = datetime.now()
        self._step("review_values", "awaiting_review", 0, "请审核本次识别值与飞书现值的差异")
        self._step("fill_values", "pending", 0, "参数值审核确认后才会写入")
        self.db.commit()
        publish_event(self.task_id, {
            "event": "task_awaiting_review",
            "data": {
                "message": "参数值差异已生成，请确认采用新值或保留现值",
                "review_rows": len(payload.get("rows") or []),
                "failed_skus": len(payload.get("failures") or {}),
            },
        })

    async def _write_approved_value_review(
        self,
        client: LarkClient,
        base_token: str,
        contexts: list[dict[str, Any]],
    ) -> None:
        """始终按已批准目标覆盖，并记录审核/写前/回读三个阶段的值。"""
        approved = approved_value_review_rows(self.task_id)
        approved_ids = {str(row.get("id") or "") for row in approved}
        review_payload = load_value_review(self.task_id)
        by_table: dict[str, list[dict[str, Any]]] = {}
        for row in review_payload.get("rows") or []:
            by_table.setdefault(str(row.get("table_id") or ""), []).append(row)
        context_by_table = {str(item.get("table_id") or ""): item for item in contexts}
        self.empty_fallback_rows = []
        for table_index, (table_id, rows) in enumerate(by_table.items(), start=1):
            context = context_by_table.get(table_id) or {}
            try:
                current_records = client.list_records(base_token, table_id, view_id=context.get("view_id") or None)
                current_by_id = {_record_id(item): _record_fields(item) for item in current_records}
            except Exception as error:
                for row in rows:
                    row.update(status="error", error_code="PREWRITE_READ_FAILED", write_result=str(error))
                    self.audit_rows.append(row)
                continue
            updates: dict[str, dict[str, str]] = {}
            rows_by_record: dict[str, list[dict[str, Any]]] = {}
            for row in rows:
                record_id = str(row.get("record_id") or "")
                current = current_by_id.get(record_id)
                if current is None:
                    row.update(status="skipped", error_code="RECORD_LEFT_VIEW", write_result="写入前记录已离开配置视图")
                    self.audit_rows.append(row)
                    continue
                field = str(row.get("target_field") or "")
                target = str(row.get("proposed_value") or "")
                prewrite_old = cell_text(current.get(field))
                try:
                    source_parts = parse_parameter_path(row.get("source_path") or field)
                except ValueError:
                    source_parts = ("", "", field)
                audit = {
                    **row,
                    "status": "candidate" if str(row.get("id") or "") in approved_ids else ("unchanged" if row.get("action") == "noop" else "protected"),
                    "path": row.get("source_image_path") or "",
                    "source_key": row.get("source_path") or field,
                    "level_1": source_parts[0] if len(source_parts) > 0 else "",
                    "level_2": source_parts[1] if len(source_parts) > 1 else "",
                    "parameter_name": source_parts[2] if len(source_parts) > 2 else field,
                    "confidence": 1.0,
                    "mapping_level": "V5相似组" if row.get("method") == "global_mapping" else "",
                    "old_value": row.get("review_old_value", ""),
                    "parameter_value": target,
                    "prewrite_old_value": prewrite_old,
                    "approved_value": target if str(row.get("id") or "") in approved_ids else cell_text(row.get("review_old_value")),
                    "external_change_detected": prewrite_old != cell_text(row.get("review_old_value")),
                    "review_action": row.get("action") or "keep",
                    "write_result": "等待按审核结果覆盖" if str(row.get("id") or "") in approved_ids else ("新旧值相同，无需写入" if row.get("action") == "noop" else "人工选择保留现值"),
                    "error_code": "",
                }
                if row.get("kind") == "dash" and prewrite_old:
                    audit.update(status="protected", approved_value=prewrite_old, write_result="写入前已有非空值，保留现值")
                elif str(row.get("id") or "") in approved_ids:
                    updates.setdefault(record_id, {})[field] = target
                    rows_by_record.setdefault(record_id, []).append(audit)
                (self.empty_fallback_rows if row.get("kind") == "dash" else self.audit_rows).append(audit)
            items = list(updates.items())
            for offset in range(0, len(items), 200):
                batch = dict(items[offset:offset + 200])
                try:
                    client.batch_update_records(base_token, table_id, batch)
                    for record_id in batch:
                        for row in rows_by_record.get(record_id, []):
                            row.update(status="written", write_result="批量覆盖成功，等待回读")
                except Exception as error:
                    for record_id in batch:
                        for row in rows_by_record.get(record_id, []):
                            row.update(status="error", error_code="WRITE_FAILED", write_result=str(error))
            expected = {
                record_id: {str(row["target_field"]): str(row["approved_value"]) for row in record_rows if row.get("status") == "written"}
                for record_id, record_rows in rows_by_record.items()
            }
            verified, verify_error = await _read_records_until_verified(
                client, base_token, table_id, view_id=context.get("view_id") or None, expected_values=expected,
            )
            for record_id, record_rows in rows_by_record.items():
                for row in record_rows:
                    if row.get("status") != "written":
                        continue
                    actual = cell_text((verified.get(record_id) or {}).get(row["target_field"]))
                    row["final_readback_value"] = actual
                    if actual == str(row["approved_value"]):
                        row.update(status="verified", write_result="回读验证成功")
                    else:
                        row.update(status="error", error_code="VERIFY_READ_FAILED" if verify_error else "VERIFY_FAILED", write_result=str(verify_error or f"回读值不一致: {actual}"))
            self._step("fill_values", "running", table_index / max(len(by_table), 1) * 100, f"已写入并验证 {table_index}/{len(by_table)} 个数据表")
        verified_rows = [row for row in self.audit_rows if row.get("status") == "verified" and row.get("kind") == "extracted"]
        self.summary["exact_writes"] = sum(row.get("method") == "exact" for row in verified_rows)
        self.summary["global_mapping_writes"] = sum(row.get("method") == "global_mapping" for row in verified_rows)
        verified_dashes = [row for row in self.empty_fallback_rows if row.get("status") == "verified"]
        self.summary["empty_fallback_writes"] = len(verified_dashes)
        self.summary["empty_fallback_skus"] = len({(row.get("table_id"), row.get("sku")) for row in verified_dashes})

    async def _finish_fill(
        self,
        client: LarkClient,
        base_token: str,
        contexts: list[dict[str, Any]],
        threshold: float,
        fill_config: dict[str, Any],
        *,
        markdown_artifact_available: bool,
        run_empty_fallback: bool = True,
    ) -> None:
        """执行审核后的飞书副作用，并统一生成最终产物。"""
        self._step(
            "fill_values", "completed", 100,
            f"精确写入 {self.summary['exact_writes']}，模型写入 {self.summary['llm_writes']}",
        )
        if run_empty_fallback:
            self._step("fill_empty_values", "running", 0, "开始为成功回填 SKU 的完整参数路径空字段填入 -")
            await self._fill_empty_values(client, base_token, contexts)
            empty_message = f"已为 {self.summary['empty_fallback_skus']} 个 SKU 补全 {self.summary['empty_fallback_writes']} 个空白字段"
        else:
            empty_message = f"已按审核中展示的决定补全 {self.summary['empty_fallback_writes']} 个空白字段"
        self._step("fill_empty_values", "completed", 100, empty_message)
        try:
            from features.field_review.verified_fill_fields import register_verified_fill_fields
            self.summary['category_fields'] = register_verified_fill_fields(
                self.db, self.task_id, contexts, self.audit_rows)
        except Exception as error:
            self.db.rollback()
            self.summary['category_fields'] = {'status': 'failed', 'error': str(error), 'added': []}
        self._step("generate_fill_log", "running", 0, "开始生成 Excel 审计日志")
        self._finalize_summary()
        if self.summary.get('category_fields', {}).get('status') == 'failed':
            self.summary['has_warnings'] = True
        log_path = settings.EXPORTS_DIR / f"{_safe_filename(self.task.name)}_填写参数日志.xlsx"
        self._build_log(log_path, threshold, fill_config)
        result_path = settings.TASKS_DIR / f"{self.task_id}_result.json"
        result_path.write_text(json.dumps({
            "fill_summary": self.summary,
            "markdown_artifact_available": markdown_artifact_available,
            "mapping_review_required": False,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        self.snapshot.log_file = str(log_path)
        self.snapshot.summary_json = json.dumps(self.summary, ensure_ascii=False)
        self.task.result_file = str(result_path)
        self.task.status = "completed"
        self.task.completed_at = datetime.now()
        self.task.updated_at = datetime.now()
        try:
            pending_fill_path(self.task_id).unlink(missing_ok=True)
        except OSError:
            pass
        self.db.commit()
        self._step("generate_fill_log", "completed", 100, "填写参数日志已生成")
        config = json.loads(self.snapshot.config_json or "{}")
        if config.get("rerun_by_skus"):
            from features.workflow.fill_artifact_service import publish_fill_artifacts
            failures = {(str(row.get("table_id")), str(row.get("record_id"))) for row in self.audit_rows
                        if row.get("error_code") == "RECORD_LEFT_VIEW" or row.get("status") == "error"}
            succeeded = [context for context in contexts
                         if (str(context.get("table_id")), str(context.get("record_id"))) not in failures]
            try:
                outcome = publish_fill_artifacts(self.db, self.task_id, base_token, succeeded)
            except Exception as error:
                outcome = {"updated": [], "errors": {"task": str(error)}}
            self.summary["latest_artifacts"] = outcome
            self.snapshot.summary_json = json.dumps(self.summary, ensure_ascii=False)
            payload = json.loads(result_path.read_text(encoding="utf-8"))
            payload["fill_summary"] = self.summary
            result_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            self.db.commit()
        publish_event(self.task_id, {"event": "task_complete", "data": {"fill_summary": self.summary}})
        if config.get("parameter_chart_followup"):
            from features.product_detail.fill_rerun_service import run_followup
            await asyncio.to_thread(run_followup, self.task_id)

    def _capture_mapping_samples(self, contexts: list[dict[str, Any]]) -> None:
        observations: list[dict[str, Any]] = []
        for context in contexts:
            image_result = context.get("image_result") or {}
            source_file = str(
                image_result.get("long_image_path")
                or image_result.get("image_path")
                or context.get("path")
                or ""
            )
            for decision in context.get("v5_mapping_decisions") or []:
                observations.append({
                    "source_path": str(decision.get("source_path") or ""),
                    "parameter_value": str(decision.get("value") or ""),
                    "first_sku": str(context.get("sku") or ""),
                    "source_file": source_file,
                    "source_task_id": self.task_id,
                })
        capture_first_parameter_samples(self.db, observations)
        capture_first_category_rule_samples(self.db, observations)

    def _prepare_fields(
        self,
        client: LarkClient,
        base_token: str,
        contexts: list[dict[str, Any]],
        field_actions: dict[str, str],
    ) -> list[dict[str, Any]]:
        """先完成全部字段校验/创建，成功后才返回可进入写入阶段的上下文。"""
        table_contexts: dict[str, list[dict[str, Any]]] = {}
        for context in contexts:
            table_contexts.setdefault(str(context["table_id"]), []).append(context)

        fields_by_table: dict[str, list[dict[str, Any]]] = {}
        missing_by_table: dict[str, dict[str, str]] = {}
        skipped: set[tuple[str, str]] = set()
        field_results = self.summary.setdefault("field_results", [])

        for table_id, table_items in table_contexts.items():
            fields = client.list_fields(base_token, table_id)
            fields_by_table[table_id] = fields
            by_name = {_field_name(field).casefold(): field for field in fields if _field_name(field)}
            targets = {
                parameter_key(parameter)
                for context in table_items
                for parameter in context.get("parameters") or []
            }
            for target in sorted(targets, key=str.casefold):
                existing = by_name.get(target.casefold())
                if existing:
                    compatible = (
                        _field_type(existing) in TEXT_FIELD_TYPES
                        and not _field_primary(existing)
                        and not bool(existing.get("is_read_only") or existing.get("read_only"))
                    )
                    if not compatible:
                        field_results.append({
                            "table_id": table_id,
                            "table_name": table_items[0]["table_name"],
                            "target_path": target,
                            "status": "blocked",
                            "message": "同名字段不是可写普通文本字段",
                        })
                        raise RuntimeError(
                            f"{table_items[0]['table_name']} 中字段 {target} 已存在，"
                            "但不是可写普通文本字段"
                        )
                    self.summary["fields_reused"] += 1
                    field_results.append({
                        "table_id": table_id,
                        "table_name": table_items[0]["table_name"],
                        "target_path": target,
                        "status": "reused",
                    })
                    continue
                action = (
                    field_actions.get(field_action_key(table_id, target))
                    or field_actions.get(target)
                    or field_actions.get(target.casefold())
                )
                if action == "disabled":
                    skipped.add((table_id, target.casefold()))
                    self.summary["fields_skipped"] += 1
                    field_results.append({
                        "table_id": table_id,
                        "table_name": table_items[0]["table_name"],
                        "target_path": target,
                        "status": "skipped",
                    })
                    continue
                if action != "create_field":
                    field_results.append({
                        "table_id": table_id,
                        "table_name": table_items[0]["table_name"],
                        "target_path": target,
                        "status": "blocked",
                        "message": "缺少已确认的字段处理动作",
                    })
                    raise RuntimeError(
                        f"{table_items[0]['table_name']} / {target} 缺少已确认的字段处理动作"
                    )
                missing_by_table.setdefault(table_id, {})[target.casefold()] = target

        total_missing = sum(len(items) for items in missing_by_table.values())
        created_count = 0
        for table_id, targets in missing_by_table.items():
            for target in targets.values():
                table_name = table_contexts[table_id][0]["table_name"]
                try:
                    client.create_text_field(base_token, table_id, target)
                except Exception as error:
                    field_results.append({
                        "table_id": table_id,
                        "table_name": table_name,
                        "target_path": target,
                        "status": "failed",
                        "message": str(error),
                    })
                    raise
                created_count += 1
                self.summary["fields_created"] += 1
                field_results.append({
                    "table_id": table_id,
                    "table_name": table_name,
                    "target_path": target,
                    "status": "created",
                })
                self._step(
                    "prepare_fields",
                    "running",
                    created_count / max(total_missing, 1) * 80,
                    f"已创建字段 {created_count}/{total_missing}",
                )

        for table_id, targets in missing_by_table.items():
            deadline = time.monotonic() + FIELD_VISIBILITY_TIMEOUT_SECONDS
            visible: dict[str, str] = {}
            while time.monotonic() < deadline:
                refreshed = client.list_fields(base_token, table_id)
                visible = {
                    _field_name(field).casefold(): _field_name(field)
                    for field in refreshed
                    if _field_name(field)
                    and _field_type(field) in TEXT_FIELD_TYPES
                    and not _field_primary(field)
                    and not bool(field.get("is_read_only") or field.get("read_only"))
                }
                if all(key in visible for key in targets):
                    fields_by_table[table_id] = refreshed
                    break
                time.sleep(FIELD_VISIBILITY_POLL_SECONDS)
            else:
                unresolved = [name for key, name in targets.items() if key not in visible]
                for target in unresolved:
                    field_results.append({
                        "table_id": table_id,
                        "table_name": table_contexts[table_id][0]["table_name"],
                        "target_path": target,
                        "status": "visibility_failed",
                        "message": "创建后未能从字段列表回读确认",
                    })
                raise RuntimeError(
                    f"字段创建后在飞书读取接口中仍不可见：{', '.join(unresolved)}"
                )

        prepared: list[dict[str, Any]] = []
        for context in contexts:
            table_id = str(context["table_id"])
            fields = fields_by_table[table_id]
            writable_names = [
                _field_name(field)
                for field in fields
                if _field_name(field)
                and _field_type(field) in TEXT_FIELD_TYPES
                and not _field_primary(field)
                and not bool(field.get("is_read_only") or field.get("read_only"))
                and _is_parameter_path_field(_field_name(field))
            ]
            retained: list[Parameter] = []
            for parameter in context.get("parameters") or []:
                target = parameter_key(parameter)
                if (table_id, target.casefold()) in skipped:
                    self._parameter_audit(
                        context,
                        parameter,
                        method="review_mapping",
                        status="skipped",
                        error_code="TASK_SKIP_MISSING_FIELD",
                        reason="人工选择本任务跳过不存在的统一目标字段",
                        write_result="未写入",
                    )
                    continue
                retained.append(parameter)
            context["parameters"] = retained
            context["target_fields"] = writable_names
            context["field_metadata"] = fields
            prepared.append(context)
        return prepared

    def _read_contexts(
        self,
        client: LarkClient,
        base_token: str,
        fill_config: dict[str, Any],
        *,
        require_image_path: bool = True,
        target_skus: list[str] | None = None,
        target_record_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        self._step("read_records", "running", 0, "开始读取所选视图")
        sku_field = str(fill_config.get("sku_field") or "商品编号")
        path_field = str(fill_config.get("path_field") or "主图详情图片路径")
        selected = fill_config.get("tables") or []
        if not selected:
            raise RuntimeError("未选择数据表和视图")
        table_by_id = {
            str(item.get("table_id") or item.get("id") or ""): item
            for item in client.list_tables(base_token)
        }
        contexts: list[dict[str, Any]] = []
        target_sku_set = set(target_record_ids or target_skus or [])
        target_candidates: dict[str, list[dict[str, Any]]] = {
            sku: [] for sku in target_sku_set
        }

        def add_valid_context(common: dict[str, Any], *, duplicate_sku: bool = False) -> None:
            from features.parameter_extraction.source_originals import find_original
            if not common["record_id"]:
                self._audit(**common, error_code="MISSING_RECORD_ID", reason="记录缺少 record_id")
            elif not common["sku"]:
                self._audit(**common, error_code="EMPTY_SKU", reason="SKU 为空")
            elif duplicate_sku:
                self._audit(**common, error_code="DUPLICATE_SKU", reason="所选视图内 SKU 重复")
            elif require_image_path and not common["path"] and not (
                common["path_parse_result"].error_code == "EMPTY_PATH"
                and find_original({**common, "image_path": ""})
            ):
                path_result = common["path_parse_result"]
                error_code = path_result.error_code or "UNSUPPORTED_PATH_FORMAT"
                reason = {
                    "EMPTY_PATH": "图片路径为空",
                    "INVALID_PATH_CHARACTERS": "图片路径包含控制字符",
                    "AMBIGUOUS_WRAPPED_UNC_HOST": "图片路径中的 UNC 主机与链接主机不一致",
                    "UNSUPPORTED_REMOTE_URL": "图片路径是暂不支持的远程 URL",
                }.get(error_code, "图片路径格式无法解析为 Windows 共享盘地址")
                self._audit(**common, error_code=error_code, reason=reason)
            else:
                # ImageLocationParseResult 只用于本轮路径校验，不能进入映射审核或
                # 待审核检查点；持久化上下文只保留已解析好的字符串 path。
                common.pop("path_parse_result", None)
                contexts.append(common)

        for index, selection in enumerate(selected, start=1):
            table_id = str(selection.get("table_id") or "")
            view_id = str(selection.get("view_id") or "")
            raw_table = table_by_id.get(table_id)
            if not raw_table:
                raise RuntimeError(f"数据表不存在或无权访问: {table_id}")
            table_name = str(raw_table.get("name") or table_id)
            views = client.list_views(base_token, table_id)
            raw_view = next(
                (
                    item
                    for item in views
                    if str(item.get("view_id") or item.get("id") or "") == view_id
                ),
                None,
            )
            if not raw_view:
                raise RuntimeError(f"{table_name} 中找不到所选视图 {view_id}")
            view_name = str(raw_view.get("view_name") or raw_view.get("name") or view_id)
            fields = client.list_fields(base_token, table_id)
            field_by_name = {_field_name(field): field for field in fields if _field_name(field)}
            if sku_field not in field_by_name:
                raise RuntimeError(f"{table_name} 缺少 SKU 字段 {sku_field}")
            if path_field not in field_by_name:
                raise RuntimeError(f"{table_name} 缺少路径字段 {path_field}")
            target_fields = [
                name
                for name, field in field_by_name.items()
                if name not in {sku_field, path_field}
                and _field_type(field) in TEXT_FIELD_TYPES
                and not _field_primary(field)
                and not bool(field.get("is_read_only") or field.get("read_only"))
                and _is_parameter_path_field(name)
            ]
            records = client.list_records(
                base_token,
                table_id,
                view_id=view_id,
            )
            self.summary["records_total"] += len(records)
            sku_counts = Counter(
                normalize_sku(_record_fields(record).get(sku_field))
                for record in records
            )
            duplicate_skus = {sku for sku, count in sku_counts.items() if sku and count > 1}
            for record in records:
                fields_value = _record_fields(record)
                sku = normalize_sku(fields_value.get(sku_field))
                key = _record_id(record) if target_record_ids else sku
                if target_sku_set and key not in target_sku_set:
                    continue
                path_result = ImageLocationParser().parse(fields_value.get(path_field))
                path = path_result.location if path_result.is_windows_path else ""
                common = {
                    "base_token": base_token,
                    "table_id": table_id,
                    "table_name": table_name,
                    "view_id": view_id,
                    "view_name": view_name,
                    "record_id": _record_id(record),
                    "sku": sku,
                    "path": path,
                    "fields": fields_value,
                    "target_fields": target_fields,
                    "field_metadata": fields,
                    "sku_field": sku_field,
                    "path_field": path_field,
                    "path_parse_result": path_result,
                }
                if target_record_ids:
                    common["value_override_key"] = "record:" + common["record_id"]
                if target_sku_set:
                    target_candidates[key].append(common)
                else:
                    add_valid_context(common, duplicate_sku=sku in duplicate_skus)
            self._step(
                "read_records",
                "running",
                index / len(selected) * 100,
                f"已读取 {index}/{len(selected)} 个数据表",
            )

        if target_sku_set:
            for sku in target_record_ids or target_skus or []:
                candidates = target_candidates[sku]
                if not candidates:
                    self._audit(
                        sku=sku,
                        status="skipped",
                        error_code="TARGET_SKU_NOT_FOUND",
                        reason="所选数据表和视图中未找到目标 SKU",
                    )
                    continue
                if len(candidates) > 1:
                    for common in candidates:
                        self._audit(
                            **common,
                            status="skipped",
                            error_code="TARGET_SKU_AMBIGUOUS",
                            reason="目标 SKU 在所选数据表和视图中不唯一",
                        )
                    continue
                self.summary["rerun_matched_sku_count"] = (
                    int(self.summary.get("rerun_matched_sku_count", 0)) + 1
                )
                add_valid_context(candidates[0])
        return contexts

    async def _match_and_write(
        self,
        client: LarkClient,
        base_token: str,
        contexts: list[dict[str, Any]],
        model_settings: ModelStageSettings | str,
        threshold: float,
    ) -> bool:
        if isinstance(model_settings, str):
            # 兼容现有服务调用与轻量测试。
            model_settings = ModelStageSettings(model=model_settings, temperature=0)
        overwrite_existing_values = bool(
            getattr(self, "overwrite_existing_values", False)
        )
        proposals_by_table: dict[str, list[dict[str, Any]]] = {}
        total = max(len(contexts), 1)
        for index, context in enumerate(contexts, start=1):
            remaining_parameters: list[Parameter] = []
            for parameter in context["parameters"]:
                remaining_parameters.append(parameter)
            split = split_exact_parameters(
                remaining_parameters, context["target_fields"]
            )
            proposal: dict[str, Any] = {
                "context": context,
                "fields": {},
                "rows": {},
            }
            v5_decision_by_target = {
                normalize_parameter_key(str(item.get("target_path") or "")).casefold(): item
                for item in context.get("v5_mapping_decisions") or []
                if item.get("retained")
            }
            for key, items in split.conflicts:
                self._audit(
                    **context,
                    status="skipped",
                    method="exact",
                    source_key=key,
                    parameter_value=" | ".join(item.参数值 for item in items),
                    error_code="PARAMETER_CONFLICT",
                    reason="同一参数键提取到多个不同值",
                )
            for key, items, target_fields in split.ambiguous:
                self._audit(
                    **context,
                    status="skipped",
                    method="exact",
                    source_key=key,
                    parameter_value=" | ".join(item.参数值 for item in items),
                    target_field=" | ".join(target_fields),
                    error_code="AMBIGUOUS_TARGET_FIELD",
                    reason=(
                        "字段清洗后重名，无法安全选择目标字段: "
                        + "、".join(target_fields)
                    ),
                    write_result="未写入",
                )
            for field_name, parameter in split.exact.items():
                old_value = context["fields"].get(field_name)
                decision = v5_decision_by_target.get(
                    normalize_parameter_key(parameter_key(parameter)).casefold()
                )
                mapped_by_group = bool(
                    decision
                    and str(decision.get("source_path") or "").casefold()
                    != str(decision.get("target_path") or "").casefold()
                )
                row = self._parameter_audit(
                    context, parameter,
                    method="global_mapping" if mapped_by_group else "exact",
                    target_field=field_name,
                    old_value=old_value,
                    confidence=1.0,
                    mapping_level="V5相似组" if mapped_by_group else "",
                    reason=(
                        f"V5 相似组裁决：{decision.get('source_path')} → {decision.get('target_path')}；{decision.get('reason')}"
                        if mapped_by_group else "复合参数键精确匹配"
                    ),
                )
                if mapped_by_group:
                    row["source_key"] = str(decision.get("source_path") or row["source_key"])
                if overwrite_existing_values or is_blank(old_value):
                    row["status"] = "candidate"
                    proposal["fields"][field_name] = parameter.参数值
                    proposal["rows"][field_name] = row
                else:
                    row["status"] = "protected"
                    row["write_result"] = "目标单元格已有值，未覆盖"

            # 全部非精确路径均应在写入前由 V5 工作台分组；此处绝不再生成
            # LLM 临时规则或任务级缺失规则，避免绕过全局映射的人工决策。
            for parameter in split.unmatched:
                self._parameter_audit(
                    context,
                    parameter,
                    method="global_mapping",
                    status="skipped",
                    error_code="UNRESOLVED_GLOBAL_MAPPING",
                    reason="全局相似组未覆盖该参数路径",
                    write_result="未写入",
                )

            if proposal["fields"]:
                proposals_by_table.setdefault(context["table_id"], []).append(proposal)
            self._step(
                "fill_values",
                "running",
                index / total * 55,
                f"已完成匹配 {index}/{len(contexts)}",
            )

        table_total = max(len(proposals_by_table), 1)
        for table_index, (table_id, proposals) in enumerate(proposals_by_table.items(), start=1):
            context = proposals[0]["context"]
            try:
                refreshed = client.list_records(
                    base_token,
                    table_id,
                    view_id=context["view_id"],
                )
            except Exception as error:
                for proposal in proposals:
                    for row in proposal["rows"].values():
                        row.update(
                            status="error",
                            error_code="PREWRITE_READ_FAILED",
                            write_result=str(error),
                        )
                continue
            current_by_id = {_record_id(item): _record_fields(item) for item in refreshed}
            update_records: dict[str, dict[str, Any]] = {}
            rows_by_record: dict[str, list[dict[str, Any]]] = {}
            for proposal in proposals:
                record_id = proposal["context"]["record_id"]
                current = current_by_id.get(record_id)
                if current is None:
                    for row in proposal["rows"].values():
                        row.update(status="skipped", error_code="RECORD_LEFT_VIEW", write_result="写入前记录已离开视图")
                    continue
                safe_fields = {}
                for field_name, value in proposal["fields"].items():
                    row = proposal["rows"][field_name]
                    if overwrite_existing_values or is_blank(current.get(field_name)):
                        safe_fields[field_name] = value
                        rows_by_record.setdefault(record_id, []).append(row)
                    else:
                        row.update(status="protected", old_value=cell_text(current.get(field_name)), write_result="写入前发现已有值，未覆盖")
                if safe_fields:
                    update_records[record_id] = safe_fields

            items = list(update_records.items())
            for offset in range(0, len(items), 200):
                batch = dict(items[offset : offset + 200])
                try:
                    client.batch_update_records(base_token, table_id, batch)
                    for record_id in batch:
                        for row in rows_by_record.get(record_id, []):
                            row.update(status="written", write_result="批量写入成功，等待回读")
                except Exception as error:
                    for record_id in batch:
                        for row in rows_by_record.get(record_id, []):
                            row.update(status="error", error_code="WRITE_FAILED", write_result=str(error))

            expected_values = {
                record_id: {
                    row["target_field"]: str(row["parameter_value"]).strip()
                    for row in rows
                    if row["status"] == "written"
                }
                for record_id, rows in rows_by_record.items()
            }
            verified_by_id, verify_error = await _read_records_until_verified(
                client,
                base_token,
                table_id,
                view_id=context["view_id"],
                expected_values=expected_values,
            )
            if verify_error:
                for rows in rows_by_record.values():
                    for row in rows:
                        if row["status"] == "written":
                            row.update(
                                status="error",
                                error_code="VERIFY_READ_FAILED",
                                write_result=str(verify_error),
                            )
                continue
            for record_id, rows in rows_by_record.items():
                verified = verified_by_id.get(record_id, {})
                for row in rows:
                    if row["status"] != "written":
                        continue
                    actual = cell_text(verified.get(row["target_field"]))
                    if actual == str(row["parameter_value"]).strip():
                        row.update(status="verified", write_result="回读验证成功")
                    else:
                        row.update(status="error", error_code="VERIFY_FAILED", write_result=f"回读值不一致: {actual}")
            self._step(
                "fill_values",
                "running",
                55 + table_index / table_total * 45,
                f"已写入并验证 {table_index}/{len(proposals_by_table)} 个数据表",
            )
        return False

    async def _fill_empty_values(
        self,
        client: LarkClient,
        base_token: str,
        contexts: list[dict[str, Any]],
    ) -> None:
        """为成功回填 SKU 的完整参数路径空字段补为 ``-``。"""
        self.empty_fallback_rows = []
        successful_records = {
            (str(row.get("table_name") or ""), str(row.get("record_id") or ""))
            for row in getattr(self, "audit_rows", [])
            if row.get("method") in {
                "exact", "global_mapping", "llm", "review_mapping", "task_llm_mapping"
            }
            and row.get("status") == "verified"
        }
        contexts_by_table: dict[str, list[dict[str, Any]]] = {}
        for context in contexts:
            if (str(context["table_name"]), str(context["record_id"])) in successful_records:
                contexts_by_table.setdefault(context["table_id"], []).append(context)

        failures: list[str] = []
        table_total = max(len(contexts_by_table), 1)
        for table_index, (table_id, table_contexts) in enumerate(
            contexts_by_table.items(), start=1
        ):
            table_name = str(table_contexts[0]["table_name"])
            try:
                current_records = client.list_records(base_token, table_id)
            except Exception as error:
                failures.append(f"{table_name} 写入前读取失败: {error}")
                continue

            current_by_id = {
                _record_id(item): _record_fields(item) for item in current_records
            }
            updates: dict[str, dict[str, str]] = {}
            rows_by_record: dict[str, list[dict[str, Any]]] = {}
            for context in table_contexts:
                record_id = context["record_id"]
                current = current_by_id.get(record_id)
                if current is None:
                    failures.append(f"{table_name} / {context['sku']} 的记录不存在")
                    continue
                empty_fields = [
                    field
                    for field in context["target_fields"]
                    if _is_parameter_path_field(field)
                    if is_blank(current.get(field))
                ]
                if not empty_fields:
                    continue
                updates[record_id] = {field: "-" for field in empty_fields}
                for field in empty_fields:
                    row = {
                        "status": "candidate",
                        "scope": "成功回填 SKU 的完整参数路径字段",
                        "table_name": table_name,
                        "view_name": context["view_name"],
                        "record_id": record_id,
                        "sku": context["sku"],
                        "target_field": field,
                        "old_value": current.get(field),
                        "write_result": "等待写入",
                        "error_code": "",
                    }
                    self.empty_fallback_rows.append(row)
                    rows_by_record.setdefault(record_id, []).append(row)

            items = list(updates.items())
            for offset in range(0, len(items), 200):
                batch = dict(items[offset : offset + 200])
                try:
                    client.batch_update_records(base_token, table_id, batch)
                    for record_id in batch:
                        for row in rows_by_record[record_id]:
                            row.update(status="written", write_result="批量写入成功，等待回读")
                except Exception as error:
                    failures.append(f"{table_name} 批量写入失败: {error}")
                    for record_id in batch:
                        for row in rows_by_record[record_id]:
                            row.update(
                                status="error",
                                error_code="EMPTY_FALLBACK_WRITE_FAILED",
                                write_result=str(error),
                            )

            pending_rows = [
                row
                for rows in rows_by_record.values()
                for row in rows
                if row["status"] == "written"
            ]
            if pending_rows:
                expected_values: dict[str, dict[str, str]] = {}
                for row in pending_rows:
                    expected_values.setdefault(row["record_id"], {})[
                        row["target_field"]
                    ] = "-"
                verified_by_id, verify_error = await _read_records_until_verified(
                    client,
                    base_token,
                    table_id,
                    view_id=None,
                    expected_values=expected_values,
                )
                if verify_error:
                    failures.append(f"{table_name} 回读失败: {verify_error}")
                for row in pending_rows:
                    current = verified_by_id.get(row["record_id"])
                    actual = current.get(row["target_field"]) if current else None
                    if cell_text(actual) == "-":
                        row.update(status="verified", write_result="回读验证成功")
                    elif not is_blank(actual):
                        row.update(
                            status="protected",
                            write_result="回读发现并发写入的非空值，已保留",
                        )
                    else:
                        row.update(
                            status="error",
                            error_code=(
                                "EMPTY_FALLBACK_VERIFY_READ_FAILED"
                                if verify_error
                                else "EMPTY_FALLBACK_VERIFY_FAILED"
                            ),
                            write_result=(str(verify_error) if verify_error else "回读后仍为空"),
                        )
                        failures.append(
                            f"{table_name} / {row['sku']} / {row['target_field']} 回读后仍为空"
                        )

            self._step(
                "fill_empty_values",
                "running",
                table_index / table_total * 100,
                f"已补全并验证 {table_index}/{len(contexts_by_table)} 个数据表",
            )

        verified_rows = [
            row for row in self.empty_fallback_rows if row["status"] == "verified"
        ]
        self.summary["empty_fallback_writes"] = len(verified_rows)
        self.summary["empty_fallback_skus"] = len(
            {(row["table_name"], row["sku"]) for row in verified_rows}
        )
        if failures:
            detail = "；".join(dict.fromkeys(failures[:5]))
            raise RuntimeError(f"空值补全未完成：{detail}")

    def _parameter_audit(
        self,
        context: dict[str, Any],
        parameter: Parameter,
        **values: Any,
    ) -> dict[str, Any]:
        source_ids = values.pop(
            "source_ids",
            ",".join(
                (context.get("fill_source_ids") or {}).get(parameter_key(parameter), ())
            ),
        )
        return self._audit(
            **context,
            source_ids=source_ids,
            source_key=parameter_key(parameter),
            level_1=parameter.一级,
            level_2=parameter.二级,
            parameter_name=parameter.参数名称,
            parameter_value=parameter.参数值,
            **values,
        )

    def _finalize_summary(self) -> None:
        self.summary["exact_writes"] = sum(
            row["method"] == "exact" and row["status"] == "verified"
            for row in self.audit_rows
        )
        self.summary["llm_writes"] = sum(
            row["method"] == "llm" and row["status"] == "verified"
            for row in self.audit_rows
        )
        self.summary["low_confidence"] = sum(
            row["status"] == "low_confidence" for row in self.audit_rows
        )
        self.summary["errors"] = sum(row["status"] == "error" for row in self.audit_rows)
        self.summary["skipped"] = sum(
            row["status"] in {"skipped", "protected"} for row in self.audit_rows
        )
        self.summary["global_mapping_writes"] = sum(
            row["method"] == "global_mapping" and row["status"] == "verified"
            for row in self.audit_rows
        )
        filled_ids = {
            source_id
            for row in self.audit_rows
            if row["status"] == "verified"
            for source_id in str(row.get("source_ids") or "").split(",")
            if source_id
        }
        records = getattr(self, "image_parameter_records", [])
        if records:
            all_ids = {item["source_record"].original_id for item in records}
            self.summary["image_parameters_total"] = len(all_ids)
            self.summary["image_parameters_filled"] = len(filled_ids & all_ids)
            self.summary["image_parameters_unfilled"] = len(all_ids - filled_ids)
        self.summary["has_warnings"] = bool(
            self.summary["errors"] or self.summary["skipped"] or self.summary["low_confidence"]
        )

    def _build_log(
        self,
        output_path: Path,
        threshold: float,
        fill_config: dict[str, Any],
    ) -> None:
        workbook = Workbook()
        summary_sheet = workbook.active
        summary_sheet.title = "任务摘要"
        summary_sheet.append(["项目", "值"])
        summary_values = [
            ("任务名称", self.task.name if self.task else self.task_id),
            ("飞书 URL", self.task.lark_url if self.task else ""),
            ("模型", self.task.model if self.task else ""),
            ("置信度阈值", threshold),
            ("SKU 字段", fill_config.get("sku_field", "")),
            ("路径字段", fill_config.get("path_field", "")),
            ("所选表/视图数", len(fill_config.get("tables") or [])),
            ("读取记录", self.summary["records_total"]),
            ("有效提取记录", self.summary["records_processed"]),
            ("续跑来源任务", self.summary.get("resume_source_task_id", "")),
            ("续跑起始 SKU", self.summary.get("resume_start_sku", "")),
            ("复用 Markdown 数", self.summary.get("resume_markdown_count", 0)),
            ("按 SKU 重跑来源任务", self.summary.get("rerun_source_task_id", "")),
            ("按 SKU 重跑数量", self.summary.get("rerun_requested_sku_count", 0)),
            ("按 SKU 匹配记录", self.summary.get("rerun_matched_sku_count", 0)),
            ("按 SKU 重跑清单", "、".join(self.summary.get("rerun_skus", []))),
            ("按 SKU 重跑模式", self.summary.get("rerun_mode", "automatic")),
            ("人工选择图片数", self.summary.get("manual_image_count", 0)),
            ("图片参数总数", self.summary.get("image_parameters_total", 0)),
            ("图片参数已填入", self.summary.get("image_parameters_filled", 0)),
            ("图片参数未填入", self.summary.get("image_parameters_unfilled", 0)),
            ("精确写入", self.summary["exact_writes"]),
            ("全局映射写入", self.summary.get("global_mapping_writes", 0)),
            ("大模型写入", self.summary["llm_writes"]),
            ("补 - 单元格", self.summary.get("empty_fallback_writes", 0)),
            ("补 - SKU", self.summary.get("empty_fallback_skus", 0)),
            ("低置信度", self.summary["low_confidence"]),
            ("跳过/保护", self.summary["skipped"]),
            ("错误", self.summary["errors"]),
            ("成功字段小类登记", (self.summary.get('category_fields') or {}).get('status', '')),
            ("本次登记核验字段数", (self.summary.get('category_fields') or {}).get('eligible_fields', 0)),
            ("新增小类标准字段", len((self.summary.get('category_fields') or {}).get('added', []))),
            ("保留已有小类字段", (self.summary.get('category_fields') or {}).get('preserved_fields', 0)),
            ("小类字段登记异常", (self.summary.get('category_fields') or {}).get('error', '')),
            ("完成时间", datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        ]
        for row in summary_values:
            summary_sheet.append(row)

        headers = [
            "状态", "匹配方式", "数据表", "视图", "record_id", "SKU", "图片路径",
            "源参数键", "图片参数序号", "一级", "二级", "参数名称", "参数值", "目标字段", "旧值",
            "全局映射层级", "映射理由", "置信度", "写入/回读结果", "错误码", "finish_reason",
            "响应长度", "最后分片元数据", "原始响应尾部摘要",
            "审核时旧值", "写入前最新旧值", "审核后目标值", "检测到外部修改", "审核动作", "最终回读结果",
        ]
        llm_sheet = workbook.create_sheet("大模型填写日志")
        detail_sheet = workbook.create_sheet("精确匹配与异常")
        missing_sheet = workbook.create_sheet("缺失参数字段")
        unfilled_image_sheet = workbook.create_sheet("未填入图片参数")
        fallback_sheet = workbook.create_sheet("空值补全日志")
        llm_sheet.append(headers)
        detail_sheet.append(headers)
        missing_sheet.append(["一级", "二级", "参数名称", "参数值", "SKU", "路径"])
        unfilled_image_sheet.append(
            ["图片参数序号", "数据表", "视图", "record_id", "SKU", "图片路径", "图片参数路径", "图片参数值", "最终状态", "目标字段", "原因", "错误码"]
        )
        fallback_sheet.append(
            [
                "状态", "补全范围", "数据表", "视图", "record_id", "SKU", "目标字段",
                "旧值", "写入/回读结果", "错误码",
                "审核时旧值", "写入前最新旧值", "审核后目标值", "检测到外部修改", "审核动作", "最终回读结果",
            ]
        )
        for row in self.audit_rows:
            target = llm_sheet if row["method"] == "llm" else detail_sheet
            target.append(
                [
                    row["status"], row["method"], row["table_name"], row["view_name"],
                    row["record_id"], row["sku"], row["path"], row["source_key"],
                    row.get("source_ids", ""),
                    row["level_1"], row["level_2"], row["parameter_name"],
                    row["parameter_value"], row["target_field"], cell_text(row["old_value"]),
                    row.get("mapping_level", ""), row["reason"], row["confidence"],
                    row["write_result"], row["error_code"],
                    row.get("finish_reason", ""), row.get("response_length"),
                    row.get("last_chunk_metadata", ""), row.get("response_tail", ""),
                    cell_text(row.get("review_old_value")), cell_text(row.get("prewrite_old_value")),
                    cell_text(row.get("approved_value")), bool(row.get("external_change_detected")),
                    row.get("review_action", ""), cell_text(row.get("final_readback_value")),
                ]
            )
            if (
                row.get("status") == "low_confidence"
                or row.get("error_code") == "NO_FIELD_MAPPING"
            ):
                missing_sheet.append(
                    [
                        row.get("level_1", ""),
                        row.get("level_2", ""),
                        row.get("parameter_name", ""),
                        row.get("parameter_value", ""),
                        row.get("sku", ""),
                        row.get("path", ""),
                    ]
                )

        audit_rows_by_source_id: dict[str, list[dict[str, Any]]] = {}
        for row in self.audit_rows:
            for source_id in str(row.get("source_ids") or "").split(","):
                if source_id:
                    audit_rows_by_source_id.setdefault(source_id, []).append(row)
        for item in getattr(self, "image_parameter_records", []):
            record = item["source_record"]
            rows = audit_rows_by_source_id.get(record.original_id, [])
            if any(row["status"] == "verified" for row in rows):
                continue
            latest = rows[-1] if rows else {}
            unfilled_image_sheet.append(
                [
                    record.original_id, item.get("table_name", ""), item.get("view_name", ""),
                    item.get("record_id", ""), item.get("sku", ""), item.get("path", ""),
                    record.original_path, record.value, latest.get("status", "skipped"),
                    latest.get("target_field", ""), latest.get("reason", "未进入填写流程"),
                    latest.get("error_code", "IMAGE_PARAMETER_NOT_FILLED"),
                ]
            )

        for row in getattr(self, "empty_fallback_rows", []):
            fallback_sheet.append(
                [
                    row["status"], row.get("scope", "成功回填 SKU 的完整参数路径字段"),
                    row["table_name"], row["view_name"], row["record_id"],
                    row["sku"], row["target_field"],
                    cell_text(row["old_value"]), row["write_result"], row["error_code"],
                    cell_text(row.get("review_old_value")), cell_text(row.get("prewrite_old_value")),
                    cell_text(row.get("approved_value")), bool(row.get("external_change_detected")),
                    row.get("review_action", ""), cell_text(row.get("final_readback_value")),
                ]
            )

        header_fill = PatternFill("solid", fgColor="1E40AF")
        status_fills = {
            "verified": PatternFill("solid", fgColor="DCFCE7"),
            "low_confidence": PatternFill("solid", fgColor="FEF3C7"),
            "error": PatternFill("solid", fgColor="FEE2E2"),
            "protected": PatternFill("solid", fgColor="E2E8F0"),
        }
        for sheet in workbook.worksheets:
            sheet.freeze_panes = "A2"
            sheet.auto_filter.ref = sheet.dimensions
            sheet.sheet_view.showGridLines = False
            for cell in sheet[1]:
                cell.fill = header_fill
                cell.font = Font(color="FFFFFF", bold=True)
                cell.alignment = Alignment(vertical="center")
            for row in sheet.iter_rows(min_row=2):
                status = str(row[0].value or "")
                if status in status_fills:
                    row[0].fill = status_fills[status]
                for cell in row:
                    cell.alignment = Alignment(vertical="top", wrap_text=True)
            for index, width in enumerate(
                [
                    14, 12, 20, 20, 24, 18, 42, 38, 22, 18, 18, 24,
                    30, 30, 24, 42, 12, 34, 22, 16, 14, 44, 56,
                ],
                start=1,
            ):
                if index <= sheet.max_column:
                    sheet.column_dimensions[chr(64 + index)].width = width
        summary_sheet.column_dimensions["A"].width = 24
        summary_sheet.column_dimensions["B"].width = 72
        for column, width in zip("ABCDEF", [18, 18, 24, 36, 20, 48], strict=True):
            missing_sheet.column_dimensions[column].width = width
        for column, width in zip("ABCDEFGHIJKL", [20, 20, 20, 24, 18, 42, 42, 42, 14, 30, 42, 28], strict=True):
            unfilled_image_sheet.column_dimensions[column].width = width
        for column, width in zip("ABCDEFGHI", [14, 20, 20, 24, 18, 32, 20, 38, 30], strict=True):
            fallback_sheet.column_dimensions[column].width = width
        output_path.parent.mkdir(parents=True, exist_ok=True)
        workbook.save(output_path)
