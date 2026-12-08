"""SKU 字段审核、新增参数字段审核和宽表填写执行器。"""

from __future__ import annotations

import asyncio
import json
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

import openpyxl
from sqlalchemy.exc import OperationalError

from api.sse import publish_event
from components import ColorService, DEFAULT_COLOR_TOKEN
from components.lark_client import LarkApiError, LarkClient
from config import settings
from database import SessionLocal
from features.workflow.task_state_writer import mark_failed
from models.task import (
    ExtractionMethod,
    ImageExtractionEngine,
    OcrFailurePolicy,
    Parameter,
    TaskStatus,
)
from schemas.task import Task, TaskConfigSnapshot, TaskStep
from features.review_data.field_import_workbook import (
    FieldImportData,
    ImportField,
    ImportRecord,
    import_data_summary,
    read_field_import_workbook,
    write_field_import_workbook,
    write_field_review_workbook,
)
from features.field_review.field_ordering_service import (
    build_order_review,
    is_new_version,
    mapped_order_parameters,
    load_order_review,
    save_order_review,
)
from features.field_review.global_field_order_service import (
    generate_global_field_order_draft,
    refresh_global_field_order_draft_if_needed,
)
from features.detail_catalog.detail_catalog_service import (
    refresh_detail_category_reviews,
    replace_sku_catalog_from_contexts,
)
from features.detail_catalog.detail_path_index_service import (
    invalidate_path_index_for_skus,
    schedule_path_index_rebuild,
)
from features.lark_sync.design_sync_trigger import request_design_sync
from features.value_fill.fill_parameter_executor import FillParameterExecutor, _field_name, _field_type, TEXT_FIELD_TYPES
from features.parameter_extraction.image_markdown_extractor import ImageMarkdownExtractor
from features.parameter_extraction.category_prompts import extraction_prompt_signature, reusable_extraction
from features.field_review.mapping_review_v5_service import (
    load_mapping_review,
    mapping_category_scope,
    mapping_review_completed,
    prepare_mapping_review,
)
from features.shared.parameter_matcher import normalize_parameter_key, normalize_sku, parameter_key
from features.shared.parameter_path import parse_parameter_path
from features.field_review.similarity_group_service import (
    apply_value_overrides,
    capture_first_category_rule_samples,
    capture_first_parameter_samples,
    resolve_parameters,
)
from features.lark_sync.syncer import is_blank_lark_value
from features.workflow.task_preflight_service import normalize_category
from features.review_data.field_task_artifacts import field_task_directory, image_scan_path, save_image_scan, task_json_path
from features.parameter_extraction.markdown_artifacts import build_markdown_artifact
from features.parameter_extraction.image_processor import create_image_processor


SKU_TASK = "sku_field_review"
ADDITIONAL_TASK = "additional_field_review"
FILL_TASK = "fill_parameters"


def _approved_export_contexts(review: dict[str, Any], all_contexts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    reviewed = review.get("contexts")
    if not isinstance(reviewed, list) or any(not isinstance(item, dict) for item in reviewed):
        raise ValueError("已确认的字段映射缺少 SKU 参数，无法生成导入表")
    source_ids = [str(item.get("record_id") or "") for item in all_contexts]
    reviewed_by_id = {str(item.get("record_id") or ""): item for item in reviewed}
    if (not source_ids or "" in source_ids or len(set(source_ids)) != len(source_ids)
            or "" in reviewed_by_id or len(reviewed_by_id) != len(reviewed)
            or set(source_ids) != set(reviewed_by_id)):
        raise ValueError("已确认的字段映射与当前 SKU 清单不一致，无法生成导入表")
    for item, record_id in zip(all_contexts, source_ids, strict=True):
        approved = reviewed_by_id[record_id]
        if (any(str(item.get(key) or "") != str(approved.get(key) or "")
                for key in ("sku", "table_id", "view_id"))
                or len(approved.get("parameters") or []) < len(item.get("parameters") or [])):
            raise ValueError("已确认的字段映射与当前 SKU 清单不一致，无法生成导入表")
    return [reviewed_by_id[record_id] for record_id in source_ids]


def _exportable_contexts(all_contexts: list[dict[str, Any]], extracted_contexts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    extracted_ids = {str(item.get("record_id") or "") for item in extracted_contexts}
    return [item for item in all_contexts if str(item.get("record_id") or "") in extracted_ids]


class FieldWorkflowCancelled(RuntimeError):
    pass


def order_review_path(task_id: str) -> Path:
    return task_json_path(task_id, "field_order_review")


def order_scope_metadata(db, task_id: str, review: dict[str, Any] | None = None) -> dict[str, Any]:
    """保存排序时的范围来自映射快照，不由前端指定。"""
    from features.product_detail.product_detail_service import load_category_order
    from features.field_review.mapping_review_v5_service import load_mapping_review
    from features.field_review.mapping_review_v5_service import mapping_review_v5_path
    if not mapping_review_v5_path(task_id).exists():
        # 旧排序审核文件没有映射快照，保持原来的全局排序行为。
        review = load_order_review(order_review_path(task_id))
        return {"global_save_paths": review["suggested_paths"], "category_orders": []}
    review = review if review is not None else load_mapping_review(task_id)
    global_paths = set()
    scoped_paths: dict[tuple[str, str], set[str]] = {}
    for context in review.get("contexts") or []:
        scope = mapping_category_scope(db, context)
        resolution = resolve_parameters(db, context.get("parameters") or [],
                                        snapshot=review["mapping_snapshot"], category_scope=scope,
                                        sku=str(context.get("sku") or ""))
        for decision in resolution.decisions:
            if not decision.get("retained") or decision.get("action") != "map":
                continue
            target = decision["target_path"]
            if str(decision.get("group_id") or "").startswith(("category:", "major:")) and scope:
                scoped_paths.setdefault(scope, set()).add(target)
            else:
                global_paths.add(target)
    return {"global_save_paths": sorted(global_paths), "category_orders": [
        {"major": scope[0], "minor": scope[1], "paths": sorted(paths),
         "version": load_category_order(db, *scope)["version"]}
        for scope, paths in sorted(scoped_paths.items())
    ]}


def rebuild_order_review_from_mapping(db, task_id: str, *, refresh_mapping: bool = False) -> dict[str, Any]:
    """基于已确认映射重算全局草案，并覆盖任务排序草案。"""
    from features.field_review.mapping_review_v5_service import load_mapping_review

    review = load_mapping_review(task_id)
    if review.get("status") != "completed" or not isinstance(review.get("mapping_snapshot"), dict):
        raise ValueError("字段映射审核尚未完成，无法切换排序来源")
    if refresh_mapping:
        from features.field_review.similarity_group_service import runtime_mapping_snapshot
        previous_snapshot = review["mapping_snapshot"]
        review["mapping_snapshot"] = {
            **runtime_mapping_snapshot(db),
            **{key: previous_snapshot[key] for key in ("path_corrections", "value_splits", "value_overrides", "discarded_source_paths") if key in previous_snapshot},
        }
        review["base_version"] = review["mapping_snapshot"]["version"]
    if not review.get("contexts"):
        raise ValueError("任务缺少原始参数检查点，无法重新映射")
    mapped_contexts: list[dict[str, Any]] = []
    for context in review.get("contexts") or []:
        resolution = resolve_parameters(
            db,
            context.get("parameters") or [],
            context=f"{context.get('table_name')} / {context.get('sku')}",
            snapshot=review["mapping_snapshot"],
            category_scope=mapping_category_scope(db, context),
            sku=str(context.get("sku") or ""),
        )
        if resolution.new_paths or resolution.collisions:
            raise ValueError(f"字段映射存在未分组路径或值冲突：{context.get('sku') or '未知 SKU'}；请返回映射设置处理")
        copied = dict(context)
        copied["is_new_version"] = is_new_version(context.get("parameters") or [])
        copied["original_parameters"] = list(context.get("parameters") or [])
        copied["parameters"] = [item.model_dump() for item in mapped_order_parameters(context.get("parameters") or [], resolution, review["mapping_snapshot"])]
        mapped_contexts.append(copied)
    global_result = generate_global_field_order_draft(
        db, trigger_task_id=task_id, current_contexts=mapped_contexts,
    )
    draft = global_result["draft"]
    from features.product_detail.product_detail_service import load_category_order
    scopes = {mapping_category_scope(db, context) for context in mapped_contexts}
    preferred_paths = list(global_result["selected_paths"])
    if len(scopes) == 1 and None not in scopes:
        preferred_paths = load_category_order(db, *next(iter(scopes)), preferred_paths)["paths"]
    if (review.get("draft") or {}).get("apply_group_rules"):
        inherited = [row for row in review.get("group_orders", []) if row.get("sources") and not row.get("conflict")]
        if inherited:
            from features.field_review.field_ordering_service import merge_field_order
            allowed = {path.casefold() for path in preferred_paths}
            sequences = [[path for path in row["paths"] if path.casefold() in allowed] for row in inherited]
            combined = list(preferred_paths)
            for sequence in sequences:
                combined = merge_field_order(combined, sequence)
            if all([path for path in combined if path in sequence] == sequence for sequence in sequences):
                preferred_paths = combined
            else:
                for row in inherited:
                    row["conflict"] = True
    payload = build_order_review(
        task_id,
        mapped_contexts,
        ordering_mode="global",
        global_order_paths=preferred_paths,
        global_order_version=int(draft["base_order_version"]),
    )
    task_paths = {
        parameter_key(item if isinstance(item, Parameter) else Parameter.model_validate(item)).casefold()
        for context in mapped_contexts for item in context.get("parameters") or []
    }
    ordered = {path.casefold() for path in payload["suggested_paths"]}
    missing = sorted(task_paths - ordered)
    if missing:
        raise ValueError(f"字段未进入全局排序草案：{missing[0]}")
    payload["group_orders"] = review.get("group_orders", [])
    payload.update(order_scope_metadata(db, task_id, review))
    payload.update({
        "global_draft_revision": int(draft["revision"]),
        "global_mapping_version": int(draft["mapping_version"]),
    })
    if refresh_mapping:
        from features.field_review.mapping_review_v5_service import mapping_review_v5_path
        review["updated_at"] = datetime.now().isoformat()
        save_order_review(mapping_review_v5_path(task_id), review)
    save_order_review(order_review_path(task_id), payload)
    return payload


def _safe_name(value: str) -> str:
    for character in '<>:"/\\|?*':
        value = value.replace(character, "_")
    return value.strip().rstrip(". ")[:100] or "字段任务"


def _result_payload(task: Task) -> dict[str, Any]:
    if not task.result_file:
        return {}
    path = Path(task.result_file)
    if not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _source_import_path(db, config: dict[str, Any]) -> Path:
    direct = str(config.get("import_file") or "").strip()
    if direct:
        path = Path(direct)
        if path.is_file():
            return path
        raise ValueError("上传的方便填写参数导入数据不存在")
    source_task_id = str(config.get("source_task_id") or "").strip()
    if not source_task_id:
        raise ValueError("任务缺少方便填写参数导入数据或上游任务")
    source = db.query(Task).filter(Task.id == source_task_id).first()
    if not source or source.status != TaskStatus.COMPLETED.value:
        raise ValueError("上游任务不存在或尚未完成")
    artifact = str(_result_payload(source).get("fill_import_artifact") or "")
    path = Path(artifact)
    if not path.is_file():
        raise ValueError("上游任务没有可用的方便填写参数导入数据")
    return path


def _read_additional_parameters(path: Path, table_name: str) -> list[Parameter]:
    if not path.is_file() or path.suffix.casefold() != ".xlsx":
        raise ValueError("新增参数字段审核目前只支持单个 .xlsx 新增字段表")
    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = workbook.active
        headers = [str(cell.value or "").strip() for cell in sheet[1]]
        missing = [name for name in ("二级", "参数名称") if name not in headers]
        if missing:
            raise ValueError(f"新增字段表缺少列：{'、'.join(missing)}")
        result: list[Parameter] = []
        for row_number, row in enumerate(sheet.iter_rows(min_row=2, values_only=True), start=2):
            values = dict(zip(headers, row))
            category = normalize_category(values.get("分类"))
            if category and category.casefold() != normalize_category(table_name).casefold():
                continue
            primary = str(values.get("一级") or "").strip()
            secondary = str(values.get("二级") or "").strip()
            name = str(values.get("参数名称") or "").strip()
            if not secondary and not name:
                continue
            if not secondary or not name:
                raise ValueError(f"新增字段表第 {row_number} 行缺少二级或参数名称")
            # 一级允许暂空，人工映射时必须选择既有一级下的完整目标路径。
            result.append(Parameter(
                一级=primary or "待映射一级",
                二级=secondary,
                参数名称=name,
                参数值=str(values.get("参数值") or "").strip(),
            ))
        if not result:
            raise ValueError(f"新增字段表没有与数据表 {table_name} 匹配的参数")
        return result
    finally:
        workbook.close()


class FieldWorkflowExecutor(FillParameterExecutor):
    """复用现有飞书读图能力，但将三个阶段的数据边界固定为宽表 Excel。"""

    async def _scan_extract_pipeline(self, config, all_contexts, reusable, manual, scan, scan_path, *, scan_only=False):
        """单个找图生产者和有限数量的提取消费者，结果逐条落盘。"""
        scan.setdefault("fallback_skus", [])
        total = max(len(all_contexts), 1)
        concurrency = max(1, int(config.get("image_concurrency", 5)))
        if config.get("image_extraction_engine") == ImageExtractionEngine.OCR.value:
            concurrency = 1
        queue = asyncio.Queue(maxsize=concurrency)
        processor = None
        extractor = None
        processor_modes = {"sku_image_mode": getattr(self.task, "sku_image_mode", "long-image"),
                           "lark_image_mode": getattr(self.task, "lark_image_mode", "sku")}
        use_ai_prompt = (
            config.get("image_extraction_engine", "ai") != ImageExtractionEngine.OCR.value
            or config.get("ocr_failure_policy") == OcrFailurePolicy.AI_FALLBACK.value
        )
        completed = set()
        for context in all_contexts:
            signature = (
                extraction_prompt_signature(
                    "extract_parameters_markdown.md",
                    str(context.get("table_name") or ""),
                    mapping_category_scope(self.db, context) if hasattr(self, "db") else None,
                )
                if use_ai_prompt else None
            )
            if context.get("parameters") and reusable_extraction(context.get("extraction_result"), signature):
                completed.add(str(context["record_id"]))
        if hasattr(self, "db"):
            self.db.rollback()

        def persist():
            save_image_scan(scan_path, scan)

        async def produce():
            nonlocal processor
            from features.parameter_extraction.field_image_scan import field_review_image_candidates
            if scan.get("images_confirmed"):
                self._step("image_process", "completed", 100, f"已复用 {len(all_contexts)} 张已确认参数图")
                for index, context in enumerate(all_contexts, start=1):
                    self._ensure_active()
                    if str(context["record_id"]) not in completed:
                        await queue.put((index, context))
                for _ in range(concurrency):
                    await queue.put(None)
                return
            for index, context in enumerate(all_contexts, start=1):
                self._ensure_active()
                record_id = str(context["record_id"])
                if record_id not in reusable and not manual.get(record_id):
                    from features.parameter_extraction.source_originals import copy_original_result
                    original = await asyncio.to_thread(copy_original_result,
                        {**context, "image_path": context.get("path") or ""},
                        field_task_directory(self.task) / "image")
                    if original:
                        context["image_result"] = original
                        reusable[record_id] = context
                if record_id not in reusable:
                    try:
                        directory, images, fallback = await asyncio.to_thread(
                            field_review_image_candidates, str(context.get("path") or "")
                        )
                    except OSError:
                        directory, images, fallback = None, [], False
                    if directory is None:
                        scan["missing_skus"].append(str(context["sku"]))
                        persist()
                        continue
                    if fallback:
                        scan["fallback_skus"].append(str(context["sku"]))
                    selection = manual.get(record_id)
                    if selection and selection.get("path") != context.get("path"):
                        selection = None
                    if fallback and not images:
                        scan["missing_skus"].append(str(context["sku"]))
                        persist()
                        continue
                    if str(context["sku"]) in (config.get("manual_image_skus") or []) and not selection:
                        scan["unavailable_skus"].append(str(context["sku"]))
                        persist()
                        continue
                    if selection:
                        available = {str(path) for path in images}
                        if not set(selection["image_paths"]).issubset(available):
                            if fallback or str(context["sku"]) in (config.get("manual_image_skus") or []):
                                scan["unavailable_skus"].append(str(context["sku"]))
                                persist()
                                continue
                            selection = None
                    if processor is None:
                        processor = await asyncio.to_thread(create_image_processor, **processor_modes,
                                                            locator_ocr_concurrency=int(config.get("locator_ocr_concurrency", 3)))
                        processor.output_dir = field_task_directory(self.task) / "image"
                        if hasattr(self, "db"):
                            self.db.rollback()
                    processor.output_stem = f"{_safe_name(str(context.get('sku') or 'SKU'))}_{index:04d}"
                    if fallback and not selection:
                        result = [await asyncio.to_thread(
                            processor.process_candidate_images, str(context["path"]), images,
                            category=str(context.get("table_name") or "未分类"),
                        )]
                    else:
                        result = await asyncio.to_thread(
                            self._process_lark_context_images, processor, [context],
                            manual_image_selection={"sku": context["sku"], "image_paths": selection["image_paths"]} if selection else None,
                        )
                    self._ensure_active()
                    context["image_result"] = result[0]
                image = context.get("image_result") or {}
                if not image.get("long_image_path"):
                    scan["unavailable_skus"].append(str(context["sku"]))
                else:
                    if not scan_only and record_id not in completed:
                        await queue.put((index, context))
                persist()
                self._step("image_process", "running", index / total * 100,
                           f"已处理长图 {index}/{len(all_contexts)}" + ("" if scan_only else "；参数提取并行进行"))
            if not scan_only:
                for _ in range(concurrency):
                    await queue.put(None)

        async def consume():
            nonlocal extractor
            while True:
                item = await queue.get()
                if item is None:
                    return
                index, context = item
                self._ensure_active()
                if extractor is None:
                    self.model_settings = self._load_model_settings(config)
                    image_settings = self.model_settings.image_extraction
                    extractor = ImageMarkdownExtractor(
                        task_id=self.task_id, model=image_settings.model,
                        thinking_enabled=image_settings.thinking_enabled, temperature=image_settings.temperature,
                        engine=ImageExtractionEngine(config.get("image_extraction_engine", "ai")),
                        failure_policy=OcrFailurePolicy(config.get("ocr_failure_policy", "strict")),
                    )
                    if getattr(extractor, "ocr", None) is not None:
                        extractor.ocr.root = field_task_directory(self.task) / "json" / "ocr"
                        extractor.ocr.artifact_directory = field_task_directory(self.task)
                self._step("extract", "running", len(completed) / total * 100,
                           f"正在提取 SKU {context['sku']}；已完成 {len(completed)}/{len(all_contexts)}")
                extracted = await self._extract_contexts(
                    extractor, [context], 1, ExtractionMethod.MARKDOWN,
                    strict_ocr=False, report_progress=False,
                )
                self._ensure_active()
                if extracted:
                    context["parameters"] = [item.model_dump() if isinstance(item, Parameter) else item
                                             for item in context.get("parameters") or []]
                    completed.add(str(context["record_id"]))
                    from features.parameter_extraction.markdown_artifacts import _safe_markdown_stem
                    markdown = (context.get("extraction_result") or {}).get("markdown")
                    if isinstance(markdown, str):
                        path = field_task_directory(self.task) / "markdown" / f"{index:04d}_{_safe_markdown_stem(context['image_result']['long_image_path'])}.md"
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text(markdown, encoding="utf-8")
                persist()
                self._step("extract", "running", len(completed) / total * 100,
                           f"已提取 {len(completed)}/{len(all_contexts)} 个 SKU")

        if scan_only:
            await produce()
        else:
            tasks = [asyncio.create_task(produce())] + [asyncio.create_task(consume()) for _ in range(concurrency)]
            try:
                await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        scan["missing_skus"] = list(dict.fromkeys(scan["missing_skus"]))
        scan["unavailable_skus"] = list(dict.fromkeys(scan["unavailable_skus"]))
        scan["fallback_skus"] = list(dict.fromkeys(scan["fallback_skus"]))
        persist()
        return [context for context in all_contexts if str(context["record_id"]) in completed]

    async def run(self) -> None:
        try:
            self.task = self.db.query(Task).filter(Task.id == self.task_id).first()
            if not self.task:
                raise RuntimeError("任务不存在")
            self.snapshot = self.db.query(TaskConfigSnapshot).filter(
                TaskConfigSnapshot.task_id == self.task_id
            ).first()
            if not self.snapshot:
                raise RuntimeError("任务配置不存在")
            config = json.loads(self.snapshot.config_json or "{}")
            task_type = self.snapshot.task_type
            self.db.commit()
            if task_type == SKU_TASK:
                await self._run_sku_review(config)
            elif task_type == ADDITIONAL_TASK:
                self._run_additional_review(config)
            elif task_type == FILL_TASK:
                await self._run_import_fill(config)
            else:
                raise RuntimeError(f"不支持的字段流程任务类型：{task_type}")
        except FieldWorkflowCancelled:
            publish_event(self.task_id, {"event": "task_cancelled", "data": {"message": "任务已取消"}})
        except Exception as error:
            self.db.rollback()
            for attempt in range(3):
                try:
                    mark_failed(self._session_factory, self.task_id, str(error))
                    break
                except OperationalError:
                    if attempt == 2:
                        logging.getLogger(__name__).exception("任务 %s 失败状态保存失败", self.task_id)
                    else:
                        time.sleep(1)
            publish_event(self.task_id, {"event": "task_error", "data": {"error": str(error)}})
        finally:
            self.db.close()

    def _ensure_active(self) -> None:
        with self._session_factory() as db:
            current = db.query(Task.status).filter(Task.id == self.task_id).scalar()
        if current is None or current == TaskStatus.CANCELLED.value:
            raise FieldWorkflowCancelled()

    def _pause_for_review(self, step: str, message: str) -> None:
        assert self.task
        self.task.status = TaskStatus.AWAITING_REVIEW.value
        self.task.updated_at = datetime.now()
        self._step(step, "awaiting_review", 0, message)
        self.db.commit()
        publish_event(self.task_id, {"event": "task_awaiting_review", "data": {"message": message}})

    def _complete(self, result: dict[str, Any]) -> None:
        assert self.task and self.snapshot
        result_path = task_json_path(self.task_id, "result")
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        self.task.result_file = str(result_path)
        self.task.status = TaskStatus.COMPLETED.value
        self.task.completed_at = datetime.now()
        self.task.updated_at = datetime.now()
        self.snapshot.summary_json = json.dumps(result.get("summary") or {}, ensure_ascii=False)
        self.db.commit()
        publish_event(self.task_id, {"event": "task_complete", "data": result})

    async def _run_sku_review(self, config: dict[str, Any]) -> None:
        assert self.task
        self._ensure_active()
        fill_config = config.get("fill_config") or {}
        selected = fill_config.get("tables") or []
        if len(selected) != 1:
            raise ValueError("SKU 字段审核每次必须且只能选择一个数据表和视图")
        (field_task_directory(self.task) / "json").mkdir(parents=True, exist_ok=True)
        contexts_cache = task_json_path(self.task_id, "sku_contexts")
        cached = json.loads(contexts_cache.read_text(encoding="utf-8")) if contexts_cache.is_file() else {}
        if cached and not (isinstance(cached, dict) and cached.get("image_scan_pending")):
            if isinstance(cached, dict):
                all_contexts = list(cached.get("all_contexts") or [])
                contexts = list(cached.get("extracted_contexts") or [])
            else:
                # 兼容开发阶段生成的旧缓存。
                all_contexts = list(cached or [])
                contexts = list(cached or [])
        else:
            scan_path = image_scan_path(self.task)
            previous_scan = json.loads(scan_path.read_text(encoding="utf-8")) if scan_path.is_file() else {}
            ignored_skus = list(previous_scan.get("ignored_skus") or [])
            ignored = {normalize_sku(sku) for sku in ignored_skus}
            confirmed_scan = bool(config.get("image_review_required") and previous_scan.get("images_confirmed"))
            force_rescan = previous_scan.get("rescan_mode") == "all"
            if confirmed_scan:
                all_contexts = list(previous_scan.get("contexts") or [])
                if not all_contexts:
                    raise ValueError("已确认参数图的任务缺少图片检查点")
                read_message = f"已加载 {len(all_contexts)} 个 SKU 的已确认参数图"
            else:
                try:
                    client = LarkClient()
                    resolved = client.resolve_url(self.task.lark_url or "")
                    base_token = str(resolved.get("base_token") or resolved.get("app_token") or "")
                    if not base_token:
                        raise ValueError("无法从飞书 URL 解析 Base token")
                    all_contexts = self._read_contexts(
                        client, base_token, fill_config, require_image_path=False
                    )
                    read_message = f"读取完成，共 {len(all_contexts)} 个 SKU"
                except LarkApiError as error:
                    if "need_user_authorization" not in str(error):
                        raise
                    saved = (cached.get("all_contexts") or previous_scan.get("contexts") or []) if isinstance(cached, dict) else previous_scan.get("contexts") or []
                    selection = selected[0]
                    if not saved or not all(
                        item.get("record_id") and item.get("sku")
                        and item.get("table_id") == selection.get("table_id")
                        and item.get("view_id") == selection.get("view_id")
                        for item in saved
                    ):
                        raise
                    all_contexts = saved
                    read_message = f"飞书授权暂不可用，沿用本任务已保存的 {len(all_contexts)} 条记录路径"
            active_contexts = [context for context in all_contexts if normalize_sku(context.get("sku")) not in ignored]
            self._step("read_records", "completed", 100, read_message)
            self._step("image_process", "running", 0, "正在复用已确认参数图" if confirmed_scan else "开始查找全部 SKU 参数图")
            manual = previous_scan.get("manual_selections") or {}
            from features.parameter_extraction.field_image_scan import reusable_image_contexts
            previous_contexts = {(item.get("table_id"), item.get("record_id")): item
                                 for item in (cached.get("all_contexts") or [])} if isinstance(cached, dict) else {}
            previous_contexts.update({(item.get("table_id"), item.get("record_id")): item
                                      for item in previous_scan.get("contexts") or []})
            reusable = {} if force_rescan else reusable_image_contexts(
                active_contexts, list(previous_contexts.values()), manual,
            )
            if force_rescan:
                for context in active_contexts:
                    for key in ("image_result", "extraction_result", "parameters", "source_type", "source_file"):
                        context.pop(key, None)
            review_required = bool(config.get("image_review_required"))
            images_confirmed = confirmed_scan and len(reusable) == len(active_contexts)
            for context in active_contexts:
                old = reusable.get(str(context.get("record_id")))
                if old:
                    for key in ("image_result", "extraction_result", "parameters", "source_type", "source_file"):
                        if key in old:
                            context[key] = old[key]
            if ExtractionMethod(config.get("extraction_method", "markdown")) != ExtractionMethod.MARKDOWN:
                raise ValueError("SKU 字段审核仅支持 Markdown 中转提取")
            scan = {"contexts": all_contexts, "missing_skus": [], "unavailable_skus": [], "fallback_skus": [],
                    "manual_selections": manual, "images_confirmed": images_confirmed,
                    "ignored_skus": ignored_skus}
            scan_path.parent.mkdir(parents=True, exist_ok=True)
            contexts = await self._scan_extract_pipeline(
                config, active_contexts, reusable, manual, scan, scan_path,
                **({"scan_only": True} if review_required and not images_confirmed else {}),
            )
            if review_required and not images_confirmed:
                contexts_cache.write_text(json.dumps({
                    "all_contexts": all_contexts, "extracted_contexts": [], "image_scan_pending": True,
                }, ensure_ascii=False, default=str), encoding="utf-8")
                message = ("请补全参数图并重新扫描" if scan["missing_skus"] or scan["unavailable_skus"]
                           else f"已拼接 {len(active_contexts)} 个 SKU 的参数图，请核对后确认开始提取")
                self._pause_for_review("image_process", message)
                return
            processable = [context for context in active_contexts if (context.get("image_result") or {}).get("long_image_path")]
            build_markdown_artifact(
                self.task_id,
                [(str(context["image_result"]["long_image_path"]), str(context["table_name"])) for context in processable],
                {str(index): context.get("extraction_result") or {} for index, context in enumerate(processable)},
                allow_failed=True, task_directory=field_task_directory(self.task),
            )
            for context in contexts:
                context["source_type"] = "reference_sku"
                context["source_file"] = str(context["image_result"]["long_image_path"])
            incomplete = len(contexts) != len(active_contexts)
            contexts_cache.write_text(json.dumps({
                "all_contexts": all_contexts, "extracted_contexts": contexts,
                "image_scan_pending": incomplete,
            }, ensure_ascii=False, default=str), encoding="utf-8")
            if scan["missing_skus"] or scan["unavailable_skus"]:
                self._step("extract", "running", len(contexts) / max(len(active_contexts), 1) * 100,
                           f"已保存 {len(contexts)} 个 SKU 的提取结果，等待补扫")
                self._pause_for_review("image_process", f"路径无可用图片 {len(scan['missing_skus'])} 个；待人工选择参数图 {len(scan['unavailable_skus'])} 个，请补充路径或手动选图后重新扫描")
                return
            if incomplete:
                failed = [str(context["sku"]) for context in active_contexts if not context.get("parameters")]
                raise ValueError("参数提取未完成，已保存成功结果，请重试：" + "、".join(failed))
            if not contexts:
                raise ValueError("全部 SKU 均未提取到有效参数")
            self._step("image_process", "completed", 100, (f"已复用 {len(active_contexts)} 张已确认参数图" if images_confirmed else f"已处理 {len(active_contexts)} 个 SKU 的长图"))
            self._step("extract", "completed", 100, f"已提取 {len(contexts)} 个 SKU")

        # 新版判断必须使用尚未映射的原始一级标题，随后随上下文进入映射快照。
        for context in contexts:
            context["is_new_version"] = is_new_version(context.get("parameters") or [])

        from features.field_review.meeting_review_service import recover_committed
        recover_committed(self.db, self.task_id)
        review, _ = prepare_mapping_review(
            self.db, task_id=self.task_id, phase="extract_premerge", contexts=contexts,
            reuse_completed=not (isinstance(cached, dict) and cached.get("image_scan_pending")),
            ai_sort_before_review=True,
        )
        if review.get("status") != "completed":
            self._pause_for_review("review_mappings", "请审核全部 SKU 的字段映射")
            return
        all_contexts = _exportable_contexts(all_contexts, contexts)
        contexts = _approved_export_contexts(review, all_contexts)
        snapshot = review.get("mapping_snapshot")
        mapped_contexts: list[dict[str, Any]] = []
        observations: list[dict[str, Any]] = []
        for context in contexts:
            category_scope = mapping_category_scope(self.db, context)
            resolution = resolve_parameters(
                self.db,
                context.get("parameters") or [],
                context=f"{context.get('table_name')} / {context.get('sku')}",
                snapshot=snapshot if isinstance(snapshot, dict) else None,
                category_scope=category_scope,
                sku=str(context.get("sku") or ""),
            )
            if resolution.new_paths or resolution.collisions:
                raise RuntimeError("字段映射审核仍存在未处理路径或碰撞")
            copied = dict(context)
            copied["original_parameters"] = list(context.get("parameters") or [])
            copied["parameters"] = [item.model_dump() for item in mapped_order_parameters(context.get("parameters") or [], resolution, snapshot)]
            mapped_contexts.append(copied)
            for item in resolution.parameters:
                observations.append({
                    "source_path": parameter_key(item),
                    "parameter_value": item.参数值,
                    "first_sku": context.get("sku", ""),
                    "first_category": context.get("table_name", ""),
                    "major_category": category_scope[0] if category_scope else "",
                    "minor_category": category_scope[1] if category_scope else "",
                    "source_file": context.get("source_file", ""),
                    "source_task_id": self.task_id,
                })
        capture_first_parameter_samples(self.db, observations)
        capture_first_category_rule_samples(self.db, observations)
        self._step("review_mappings", "completed", 100, "字段映射审核已完成")

        order_path = order_review_path(self.task_id)
        try:
            order_review = load_order_review(order_path)
        except ValueError:
            order_review = {}
        if order_review.get("status") != "completed":
            order_review = rebuild_order_review_from_mapping(self.db, self.task_id)
        if order_review.get("status") != "completed":
            self._pause_for_review("review_order", "请审核字段排序；低置信度字段可在同一二级内拖拽")
            return
        self._step("review_order", "completed", 100, "字段排序审核已完成")
        self._step("generate_artifacts", "running", 0, "开始生成字段审核表与方便填写参数导入数据")
        data = self._sku_import_data(all_contexts, mapped_contexts, order_review)
        output_dir = field_task_directory(self.task) / "Excel"
        import_path = write_field_import_workbook(data, output_dir / f"{_safe_name(data.table_name)}_方便填写参数.xlsx")
        review_path = write_field_review_workbook(data, output_dir / f"{_safe_name(data.table_name)}_SKU字段审核.xlsx", include_flags=False)
        self.task.review_file = str(review_path)
        catalog_contexts = mapped_contexts if review.get("meeting_review") else [
            {**context, "parameters": apply_value_overrides(context.get("parameters") or [], snapshot.get("value_overrides") or {}, str(context.get("sku") or ""))}
            for context in contexts
        ]
        catalog_summary = replace_sku_catalog_from_contexts(
            self.db,
            catalog_contexts,
            task_id=self.task_id,
            completed_at=datetime.now(),
            replace_same_task=True,
        )
        refresh_detail_category_reviews(self.db)
        invalidate_path_index_for_skus(
            self.db,
            [str(context.get("sku") or "") for context in contexts],
        )
        # 目录和任务成功状态必须同一事务提交；这里不能调用会提前 commit 的 _step。
        generate_step = self.db.query(TaskStep).filter(
            TaskStep.task_id == self.task_id,
            TaskStep.step == "generate_artifacts",
        ).first()
        if generate_step:
            generate_step.status = "completed"
            generate_step.progress = 100
            generate_step.message = "两份 Excel 已生成，SKU 参数目录已更新"
            generate_step.error = None
        self._complete({
            "fill_import_artifact": str(import_path),
            "sku_review_artifact": str(review_path),
            "order_review_artifact": str(order_path),
            "summary": {**import_data_summary(data), "detail_catalog": catalog_summary},
        })
        request_design_sync()
        refresh_global_field_order_draft_if_needed(
            self.db, trigger_task_id=self.task_id,
        )
        schedule_path_index_rebuild()

    def _load_model_settings(self, config: dict[str, Any]):
        from models.task import ModelSettings
        raw = config.get("model_settings")
        return ModelSettings.model_validate(raw) if isinstance(raw, dict) else ModelSettings()

    def _sku_import_data(
        self,
        all_contexts: list[dict[str, Any]],
        mapped_contexts: list[dict[str, Any]],
        order_review: dict[str, Any],
    ) -> FieldImportData:
        assert self.task
        final_paths = list(order_review.get("final_paths") or [])
        stats = {
            item["path"]: item
            for group in order_review.get("groups") or []
            for item in group.get("fields") or []
        }
        values_by_record: dict[str, dict[str, str]] = {}
        for context in mapped_contexts:
            values: dict[str, str] = {}
            for raw in context.get("parameters") or []:
                item = Parameter.model_validate(raw)
                path = parameter_key(item)
                if path in values and values[path] != item.参数值:
                    raise ValueError(f"SKU {context.get('sku')} 的字段 {path} 存在冲突值")
                values[path] = item.参数值
            values_by_record[str(context.get("record_id") or "")] = values
        records = [
            ImportRecord(
                record_id=str(context.get("record_id") or ""),
                sku=normalize_sku(context.get("sku")),
                values=values_by_record.get(str(context.get("record_id") or ""), {}),
            )
            for context in all_contexts
        ]
        unexported = {path for values in values_by_record.values() for path in values} - set(final_paths)
        if unexported:
            raise ValueError(f"字段排序遗漏已审核参数，无法生成导入表：{sorted(unexported)[0]}")
        first_context = all_contexts[0]
        fields: list[ImportField] = []
        for path in final_paths:
            primary, secondary, name = parse_parameter_path(path)
            item = stats[path]
            fields.append(ImportField(
                primary=primary,
                secondary=secondary,
                name=name,
                sample_value=str(item.get("sample_value") or ""),
                coverage=int(item.get("coverage") or 0),
                median_position=float(item.get("median_position") or 0),
                confidence=float(item.get("confidence") or 0),
                conflict_evidence="；".join(item.get("conflict_evidence") or []),
            ))
        return FieldImportData(
            table_id=str(first_context.get("table_id") or ""),
            table_name=str(first_context.get("table_name") or ""),
            view_id=str(first_context.get("view_id") or ""),
            view_name=str(first_context.get("view_name") or ""),
            sku_field=str(first_context.get("sku_field") or "商品编号"),
            fields=fields,
            records=records,
            source_task_id=self.task_id,
            lark_url=self.task.lark_url or "",
        )

    def _run_additional_review(self, config: dict[str, Any]) -> None:
        assert self.task
        (field_task_directory(self.task) / "json").mkdir(parents=True, exist_ok=True)
        self._ensure_active()
        self._step("read_import", "running", 0, "读取 SKU 字段审核导入数据")
        source_path = _source_import_path(self.db, config)
        data = read_field_import_workbook(source_path)
        parameters = _read_additional_parameters(Path(self.task.add_field_file or ""), data.table_name)
        self._step("read_import", "completed", 100, f"读取 {len(data.records)} 个 SKU、{len(parameters)} 条新增参数")
        allowed_primary = sorted({item.primary for item in data.fields})
        context = {
            "category": data.table_name,
            "table_name": data.table_name,
            "table_id": data.table_id,
            "view_id": data.view_id,
            "view_name": data.view_name,
            "sku": "新增参数表",
            "source_type": "additional",
            "source_file": self.task.add_field_file or "",
            "allowed_primary": allowed_primary,
            "target_fields": [item.path for item in data.fields],
            "parameters": parameters,
        }
        review, _ = prepare_mapping_review(
            self.db, task_id=self.task_id, phase="extract_premerge", contexts=[context]
        )
        if review.get("status") != "completed":
            self._pause_for_review("review_mappings", "请审核新增参数字段映射")
            return
        resolution = resolve_parameters(
            self.db,
            parameters,
            context=f"{data.table_name} / 新增参数表",
            snapshot=review.get("mapping_snapshot") if isinstance(review.get("mapping_snapshot"), dict) else None,
            category_scope=mapping_category_scope(self.db, context),
            sku=str(context.get("sku") or ""),
        )
        if resolution.new_paths or resolution.collisions:
            raise RuntimeError("新增参数字段映射仍存在未处理路径或碰撞")
        self._step("review_mappings", "completed", 100, "新增参数字段映射审核已完成")
        self._step("merge_additional", "running", 0, "将新增字段插入对应一二级末尾")
        self._merge_additional(data, resolution.parameters)
        self._step("merge_additional", "completed", 100, "新增参数字段已合并")
        self._step("generate_artifacts", "running", 0, "生成审核表与方便填写参数导入数据")
        output_dir = field_task_directory(self.task) / "Excel"
        import_path = write_field_import_workbook(data, output_dir / f"{_safe_name(data.table_name)}_新增参数_方便填写参数.xlsx")
        review_path = write_field_review_workbook(data, output_dir / f"{_safe_name(data.table_name)}_新增参数审核.xlsx", include_flags=True)
        self.task.review_file = str(review_path)
        self._step("generate_artifacts", "completed", 100, "两份 Excel 已生成")
        self._complete({
            "fill_import_artifact": str(import_path),
            "additional_review_artifact": str(review_path),
            "source_import_artifact": str(source_path),
            "summary": import_data_summary(data),
        })
        refresh_global_field_order_draft_if_needed(
            self.db, trigger_task_id=self.task_id,
        )

    @staticmethod
    def _merge_additional(data: FieldImportData, additions: list[Parameter]) -> None:
        """将新增参数表合并到 SKU 审核产物。

        ``data.fields`` 只来自当前任务参与审核的 SKU 映射结果。因此完整路径
        已在其中出现，就代表至少一个当前 SKU 已提取并映射过该字段：它不是新增
        字段，不能被新增参数表的参考值覆盖，也不能参与整列填色。
        """
        by_path = {item.path.casefold(): item for item in data.fields}
        reference_by_path: dict[str, str] = {}
        for parameter in additions:
            path = parameter_key(parameter)
            key = path.casefold()
            reference = str(parameter.参数值 or "").strip()
            if key in reference_by_path and reference_by_path[key] != reference:
                raise ValueError(f"新增参数字段 {path} 存在多个不同参考值")
            reference_by_path[key] = reference
            existing = by_path.get(key)
            if existing:
                # 当前 SKU 已映射的完整路径始终是旧字段。即便审核统计中没有
                # 可展示的示例值，也不能用新增表参考值补入，避免后续出现
                # “参考:” 写入或错误整列填色。
                existing.is_new = False
                existing.reference_value = ""
                continue
            if parameter.一级 not in {item.primary for item in data.fields}:
                raise ValueError(f"新增参数一级不在 SKU 既有一级中：{parameter.一级}")
            new_field = ImportField(
                primary=parameter.一级,
                secondary=parameter.二级,
                name=parameter.参数名称,
                sample_value=reference,
                is_new=True,
                coverage=0,
                confidence=1,
                reference_value=reference,
            )
            same_secondary = [
                index for index, item in enumerate(data.fields)
                if item.primary == new_field.primary and item.secondary == new_field.secondary
            ]
            same_primary = [
                index for index, item in enumerate(data.fields)
                if item.primary == new_field.primary
            ]
            insert_at = (same_secondary[-1] if same_secondary else same_primary[-1]) + 1
            data.fields.insert(insert_at, new_field)
            by_path[key] = new_field
            for record in data.records:
                record.values[new_field.path] = f"参考:{reference}"

    async def _run_import_fill(self, config: dict[str, Any]) -> None:
        assert self.task
        self._ensure_active()
        self._step("read_import", "running", 0, "读取方便填写参数导入数据")
        source_path = _source_import_path(self.db, config)
        data = read_field_import_workbook(source_path)
        client = LarkClient()
        resolved = client.resolve_url(self.task.lark_url or "")
        base_token = str(resolved.get("base_token") or resolved.get("app_token") or "")
        if not base_token:
            raise ValueError("无法从飞书 URL 解析 Base token")
        if resolved.get("table_id") and str(resolved["table_id"]) != data.table_id:
            raise ValueError("飞书链接指定的数据表与导入数据不一致")
        if resolved.get("view_id") and str(resolved["view_id"]) != data.view_id:
            raise ValueError("飞书链接指定的视图与导入数据不一致")
        self._step("read_import", "completed", 100, f"读取 {len(data.records)} 个 SKU、{len(data.fields)} 个字段")
        self._step("prepare_fields", "running", 0, "校验并创建缺失字段")
        existing = {_field_name(item): item for item in client.list_fields(base_token, data.table_id)}
        created: list[str] = []
        created_ids: dict[str, str] = {}
        for index, field in enumerate(data.fields, start=1):
            self._ensure_active()
            raw = existing.get(field.path)
            if raw and (
                _field_type(raw) not in TEXT_FIELD_TYPES
                or bool(raw.get("is_primary") or raw.get("is_primary_field") or raw.get("primary"))
                or bool(raw.get("is_read_only") or raw.get("read_only"))
            ):
                raise ValueError(f"飞书字段已存在但不是可写文本字段：{field.path}")
            if raw is None:
                field_id = client.create_text_field(base_token, data.table_id, field.path)
                created.append(field.path)
                created_ids[field.path] = field_id
                # 飞书字段创建接口上限为每秒 10 次，保留安全余量。
                time.sleep(0.11)
            self._step("prepare_fields", "running", index / len(data.fields) * 100, f"已准备 {index}/{len(data.fields)} 个字段")
        if created_ids:
            deadline = time.monotonic() + 30
            while True:
                visible_ids = {
                    str(item.get("field_id") or item.get("id") or "")
                    for item in client.list_fields(base_token, data.table_id)
                }
                missing = [name for name, field_id in created_ids.items() if field_id not in visible_ids]
                if not missing:
                    break
                if time.monotonic() >= deadline:
                    raise ValueError(f"字段创建成功但 30 秒内未能读取到：{', '.join(missing[:5])}")
                time.sleep(1)
        self._step("prepare_fields", "completed", 100, f"新建 {len(created)} 个字段")

        self._step("apply_field_colors", "running", 0, "按新增字段标记设置整列颜色")
        # ColorService 使用 Playwright 同步 API。当前任务已在 asyncio 循环中运行，
        # 因此仅将浏览器填色对账转交给工作线程，避免同步 API 占用当前事件循环。
        color_summary = await self._reconcile_import_field_colors_in_worker(
            client, base_token, data
        )
        if color_summary["errors"]:
            self._step(
                "apply_field_colors",
                "completed",
                100,
                f"字段颜色设置完成，但有 {len(color_summary['errors'])} 项未成功",
            )
        else:
            self._step(
                "apply_field_colors",
                "completed",
                100,
                f"已新增/校正 {color_summary['applied']} 个字段颜色",
            )

        self._step("fill_values", "running", 0, "按 record_id 总是覆盖写入参数值")
        current_records = client.list_records(base_token, data.table_id, view_id=data.view_id)
        current_ids = {
            str(item.get("record_id") or item.get("id") or "")
            for item in current_records
        }
        missing_ids = [item.record_id for item in data.records if item.record_id not in current_ids]
        if missing_ids:
            raise ValueError(f"导入数据中有 {len(missing_ids)} 条记录已离开目标视图，未执行任何写入")
        updates = {
            record.record_id: {
                field.path: record.values.get(field.path, "")
                for field in data.fields
                if field.path in record.values
            }
            for record in data.records
        }
        items = list(updates.items())
        for offset in range(0, len(items), 200):
            self._ensure_active()
            batch = dict(items[offset:offset + 200])
            client.batch_update_records(base_token, data.table_id, batch)
            self._step("fill_values", "running", min(offset + len(batch), len(items)) / len(items) * 100, f"已覆盖写入 {min(offset + len(batch), len(items))}/{len(items)} 个 SKU")
        expected = updates
        deadline = time.monotonic() + 10
        mismatches: list[str] = []
        while True:
            refreshed = client.list_records(base_token, data.table_id, view_id=data.view_id)
            values_by_id = {
                str(item.get("record_id") or item.get("id") or ""): (
                    item.get("fields") if isinstance(item.get("fields"), dict) else item
                )
                for item in refreshed
            }
            mismatches = []
            for record_id, fields in expected.items():
                actual = values_by_id.get(record_id) or {}
                for name, value in fields.items():
                    if str(actual.get(name) or "").strip() != str(value or "").strip():
                        mismatches.append(f"{record_id} / {name}")
            if not mismatches or time.monotonic() >= deadline:
                break
            time.sleep(0.5)
        if mismatches:
            raise ValueError(f"写入后回读验证失败，共 {len(mismatches)} 个单元格不一致")
        self._step("fill_values", "completed", 100, "参数值覆盖写入完成")

        self._step("fill_empty_values", "running", 0, "为剩余空白参数单元格补 -")
        empty_summary = self._fill_import_empty_values(client, base_token, data)
        self._step(
            "fill_empty_values",
            "completed",
            100,
            f"已补全并验证 {empty_summary['filled']} 个空白参数单元格",
        )
        summary = {
            **import_data_summary(data),
            "fields_created": created,
            "records_updated": len(data.records),
            "values_written": sum(len(value) for value in updates.values()),
            "colors_applied": color_summary["applied"],
            "colors_removed": color_summary["removed"],
            "color_errors": color_summary["errors"],
            "empty_fallback_writes": empty_summary["filled"],
            "empty_fallback_protected": empty_summary["protected"],
            "source_import_artifact": str(source_path),
        }
        self._complete({"fill_summary": summary, "summary": summary})

    async def _reconcile_import_field_colors_in_worker(
        self,
        client: LarkClient,
        base_token: str,
        data: FieldImportData,
    ) -> dict[str, Any]:
        """在独立线程执行同步 Playwright 填色，不能阻塞任务事件循环。"""
        return await asyncio.to_thread(
            self._reconcile_import_field_colors, client, base_token, data
        )

    def _reconcile_import_field_colors(
        self,
        client: LarkClient,
        base_token: str,
        data: FieldImportData,
    ) -> dict[str, Any]:
        """将导入表的“是否新增”标记同步为飞书整列颜色。"""
        summary: dict[str, Any] = {"applied": 0, "removed": 0, "errors": []}
        fields_by_name = {
            _field_name(item): item
            for item in client.list_fields(base_token, data.table_id)
        }
        targets = [
            (
                str(raw.get("field_id") or raw.get("id") or ""),
                field.path,
                field.is_new,
            )
            for field in data.fields
            if (raw := fields_by_name.get(field.path))
            and str(raw.get("field_id") or raw.get("id") or "")
        ]
        if not targets:
            return summary
        try:
            raw_views = client.list_views(base_token, data.table_id)
            views = [
                {
                    "view_id": str(item.get("id") or item.get("view_id") or ""),
                    "view_name": str(item.get("name") or item.get("view_name") or "表格"),
                }
                for item in raw_views
                if str(item.get("type") or item.get("view_type") or "") in {"grid", "1", "table"}
                and str(item.get("id") or item.get("view_id") or "")
            ]
            if not views and data.view_id:
                views = [{"view_id": data.view_id, "view_name": data.view_name or "表格"}]
            if not views:
                summary["errors"].append("未找到可设置整列颜色的表格视图")
                return summary
            results = ColorService().reconcile_table_colors(
                self.task.lark_url or data.lark_url,
                data.table_id,
                views,
                targets,
                DEFAULT_COLOR_TOKEN,
            )
            summary["applied"] = sum(item.get("action") == "apply" for item in results)
            summary["removed"] = sum(item.get("action") == "remove" for item in results)
        except Exception as error:
            # 颜色依赖浏览器登录态；写值流程不应因其不可用而回滚。
            summary["errors"].append(str(error))
        return summary

    def _fill_import_empty_values(
        self,
        client: LarkClient,
        base_token: str,
        data: FieldImportData,
    ) -> dict[str, int]:
        """将本次导入 SKU 的完整参数路径剩余空值补为 ``-`` 并回读验证。"""
        records = client.list_records(base_token, data.table_id, view_id=data.view_id or None)
        current_by_id = {
            str(item.get("record_id") or item.get("id") or ""):
            (item.get("fields") if isinstance(item.get("fields"), dict) else item)
            for item in records
        }
        field_paths = [item.path for item in data.fields]
        updates: dict[str, dict[str, str]] = {}
        for record in data.records:
            current = current_by_id.get(record.record_id)
            if current is None:
                raise ValueError(f"记录已离开目标视图，无法补全空值：{record.record_id}")
            empty_fields = [name for name in field_paths if is_blank_lark_value(current.get(name))]
            if empty_fields:
                updates[record.record_id] = {name: "-" for name in empty_fields}

        for offset in range(0, len(updates), 200):
            batch = dict(list(updates.items())[offset:offset + 200])
            client.batch_update_records(base_token, data.table_id, batch)

        if not updates:
            return {"filled": 0, "protected": 0}
        deadline = time.monotonic() + 10
        filled = 0
        protected = 0
        failures: list[str] = []
        while True:
            refreshed = client.list_records(base_token, data.table_id, view_id=data.view_id or None)
            refreshed_by_id = {
                str(item.get("record_id") or item.get("id") or ""):
                (item.get("fields") if isinstance(item.get("fields"), dict) else item)
                for item in refreshed
            }
            filled = 0
            protected = 0
            failures = []
            for record_id, expected in updates.items():
                actual = refreshed_by_id.get(record_id)
                if actual is None:
                    failures.append(f"{record_id} 回读不存在")
                    continue
                for field_name in expected:
                    value = actual.get(field_name)
                    if str(value or "").strip() == "-":
                        filled += 1
                    elif not is_blank_lark_value(value):
                        protected += 1
                    else:
                        failures.append(f"{record_id} / {field_name}")
            if not failures or time.monotonic() >= deadline:
                break
            time.sleep(0.5)
        if failures:
            raise ValueError(f"空值补全回读验证失败，共 {len(failures)} 个单元格：{'；'.join(failures[:5])}")
        return {"filled": filled, "protected": protected}
