"""
任务执行器 - 核心业务逻辑
"""
import json
from pathlib import Path
from typing import Optional
from datetime import datetime
import re
import tempfile
import zipfile
import openpyxl
from PIL import Image
from openpyxl.styles import Font, PatternFill, Alignment
from sqlalchemy.orm import Session

from schemas.task import Task, TaskConfigSnapshot, TaskStep
from api.sse import publish_event
from config import settings
from features.parameter_extraction.image_processor import ImageProcessor, create_image_processor
from features.parameter_extraction.parameter_extractor import ExtractionOutput, ParameterExtractor
from features.parameter_extraction.category_prompts import reusable_extraction
from features.parameter_extraction.markdown_artifacts import build_markdown_artifact
from features.parameter_extraction.merger import MERGE_ORDER_VERSION, Merger
from features.lark_sync.syncer import Syncer
from features.review_data.review_naming import build_review_filename
from features.field_review.mapping_review_v5_service import mapping_category_scope
from models.task import (
    ExtractionMethod,
    ImageExtractionEngine,
    OcrFailurePolicy,
    Parameter,
    ModelSettings,
)
from components import LarkClient
from llm_config import (
    DEFAULT_SCHEMA_MODEL,
    JSON_SCHEMA_MODELS,
    normalize_schema_model,
)


ADD_FIELD_FILENAME_PATTERN = re.compile(r"^(.+)-新增参数\.xlsx$")


class TaskCancelled(Exception):
    """任务收到用户取消请求。"""


class TaskExecutor:
    """任务执行器"""
    
    STEPS = ["image_process", "extract", "merge", "generate_review", "sync"]
    STEP_NAMES = {
        "image_process": "图片处理",
        "extract": "大模型提取参数",
        "merge": "合并参数",
        "generate_review": "生成审核表",
        "sync": "同步到飞书"
    }
    
    def __init__(self, db: Session, task_id: str):
        self.db = db
        self.task_id = task_id
        self.task: Optional[Task] = None
        self._checkpoint: dict = {}

    @property
    def _checkpoint_path(self) -> Path:
        return settings.TASKS_DIR / f"{self.task_id}_checkpoint.json"

    def _load_checkpoint(self) -> None:
        """读取失败续跑的持久化中间结果；损坏文件不阻断一次全新执行。"""
        try:
            payload = json.loads(self._checkpoint_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            self._checkpoint = {}
            return
        self._checkpoint = payload if isinstance(payload, dict) else {}

    def _merge_cache_is_current(self) -> bool:
        """仅复用由当前排序算法生成的合并结果。"""
        return self._checkpoint.get("merge_order_version") == MERGE_ORDER_VERSION

    def _save_checkpoint(self, *, stage: str, **values: object) -> None:
        """原子写入可恢复检查点，避免进程中断留下半份 JSON。"""
        self._checkpoint.update(values)
        self._checkpoint["version"] = 1
        self._checkpoint["stage"] = stage
        self._checkpoint["updated_at"] = datetime.now().isoformat()
        self._checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = self._checkpoint_path.with_suffix(".tmp")
        temp_path.write_text(
            json.dumps(self._checkpoint, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temp_path.replace(self._checkpoint_path)

    @staticmethod
    def _restore_parameters(raw: object) -> list[Parameter]:
        if not isinstance(raw, list):
            return []
        restored: list[Parameter] = []
        for item in raw:
            if isinstance(item, dict):
                restored.append(Parameter(**item))
        return restored
    
    def _update_step(
        self, 
        step: str, 
        status: str, 
        progress: float = 0, 
        message: str = "", 
        error: Optional[str] = None
    ):
        """更新步骤状态"""
        task_step = self.db.query(TaskStep).filter(
            TaskStep.task_id == self.task_id,
            TaskStep.step == step
        ).first()
        
        if task_step:
            task_step.status = status
            task_step.progress = progress
            if message:
                task_step.message = message
            if error:
                task_step.error = error
        
        self.db.commit()
        
        # 发布 SSE 事件
        event_names = {
            "running": "step_start",
            "completed": "step_complete",
            "failed": "step_error",
            "cancelled": "step_cancelled",
        }
        publish_event(self.task_id, {
            "event": event_names.get(status, "step_progress"),
            "data": {
                "step": self.STEP_NAMES.get(step, step),
                "status": status,
                "progress": progress,
                "message": message,
                "error": error
            }
        })
    
    def _emit(self, step: str, message: str):
        """发送日志消息"""
        publish_event(self.task_id, {
            "event": "log",
            "data": {"step": self.STEP_NAMES.get(step, step), "message": message}
        })

    def _emit_activity(self, data: dict) -> None:
        """发送可供网页逐条展示的 OCR / 大模型请求明细。"""
        publish_event(self.task_id, {"event": "activity", "data": data})

    def _update_step_progress(self, step: str, progress: float, message: str) -> None:
        """持久化运行中步骤进度，并发送 PRD 约定的 step_progress。"""
        normalized_progress = max(0.0, min(float(progress), 99.0))
        task_step = self.db.query(TaskStep).filter(
            TaskStep.task_id == self.task_id,
            TaskStep.step == step,
        ).first()
        if task_step:
            task_step.status = "running"
            task_step.progress = normalized_progress
            task_step.message = message
            task_step.error = None
        self.db.commit()
        publish_event(self.task_id, {
            "event": "step_progress",
            "data": {
                "step": self.STEP_NAMES.get(step, step),
                "status": "running",
                "progress": normalized_progress,
                "message": message,
                "error": None,
            },
        })

    def _raise_if_cancelled(self) -> None:
        """从数据库刷新任务状态，在安全边界响应取消请求。"""
        if not self.task:
            return
        self.db.refresh(self.task, attribute_names=["status"])
        if self.task.status == "cancelled":
            raise TaskCancelled()

    def _create_image_processor(
        self,
        locator_ocr_concurrency: int = 3,
    ) -> ImageProcessor:
        """按任务图片模式和当前服务端配置创建图片处理器。"""
        if not self.task:
            raise RuntimeError("任务尚未加载")
        return create_image_processor(
            sku_image_mode=self.task.sku_image_mode,
            lark_image_mode=self.task.lark_image_mode,
            locator_ocr_concurrency=locator_ocr_concurrency,
        )

    def _locator_ocr_concurrency(self) -> int:
        """读取参数图定位 OCR 的独立批量并发配置。"""
        snapshot = self.db.query(TaskConfigSnapshot).filter(
            TaskConfigSnapshot.task_id == self.task_id
        ).first()
        config = json.loads(snapshot.config_json or "{}") if snapshot else {}
        requested = int(config.get("locator_ocr_concurrency", 3))
        return max(1, min(requested, settings.LOCATOR_OCR_MAX_CONCURRENCY))

    def _image_concurrency(self) -> int:
        """读取任务快照；旧任务沿用历史默认并发 3。"""
        snapshot = self.db.query(TaskConfigSnapshot).filter(
            TaskConfigSnapshot.task_id == self.task_id
        ).first()
        config = json.loads(snapshot.config_json or "{}") if snapshot else {}
        requested = int(config.get("image_concurrency", 3))
        return max(1, min(requested, settings.LLM_MAX_CONCURRENCY))

    def _schema_model(self) -> str:
        """读取新增参数归类模型；旧任务优先复用兼容的视觉模型。"""
        snapshot = self.db.query(TaskConfigSnapshot).filter(
            TaskConfigSnapshot.task_id == self.task_id
        ).first()
        config = json.loads(snapshot.config_json or "{}") if snapshot else {}
        return self._model_settings(config).schema_classification.model

    def _model_settings(self, config: Optional[dict] = None) -> ModelSettings:
        """读取任务的完整模型快照，兼容只保存旧字段的历史任务。"""
        if config is None:
            snapshot = self.db.query(TaskConfigSnapshot).filter(
                TaskConfigSnapshot.task_id == self.task_id
            ).first()
            config = json.loads(snapshot.config_json or "{}") if snapshot else {}
        raw = config.get("model_settings") if isinstance(config, dict) else None
        if isinstance(raw, dict):
            return ModelSettings.model_validate(raw)
        return ModelSettings.from_legacy(
            model=self.task.model if self.task else "qwen3.8-max",
            schema_model=(config or {}).get("schema_model", DEFAULT_SCHEMA_MODEL),
            merge_model=(config or {}).get("merge_model", settings.DEFAULT_MERGE_MODEL),
            merge_thinking_enabled=bool((config or {}).get("merge_thinking_enabled", True)),
        )

    def _extraction_method(self) -> ExtractionMethod:
        """读取任务提取方式；旧任务快照保持直接 JSON 行为。"""
        snapshot = self.db.query(TaskConfigSnapshot).filter(
            TaskConfigSnapshot.task_id == self.task_id
        ).first()
        config = json.loads(snapshot.config_json or "{}") if snapshot else {}
        return ExtractionMethod(
            config.get("extraction_method", ExtractionMethod.DIRECT_JSON.value)
        )

    def _image_extraction_engine(self) -> ImageExtractionEngine:
        """旧任务没有新字段时保持 AI 行为。"""
        snapshot = self.db.query(TaskConfigSnapshot).filter(
            TaskConfigSnapshot.task_id == self.task_id
        ).first()
        config = json.loads(snapshot.config_json or "{}") if snapshot else {}
        return ImageExtractionEngine(
            config.get("image_extraction_engine", ImageExtractionEngine.AI.value)
        )

    def _ocr_failure_policy(self) -> OcrFailurePolicy:
        snapshot = self.db.query(TaskConfigSnapshot).filter(
            TaskConfigSnapshot.task_id == self.task_id
        ).first()
        config = json.loads(snapshot.config_json or "{}") if snapshot else {}
        return OcrFailurePolicy(
            config.get("ocr_failure_policy", OcrFailurePolicy.STRICT.value)
        )

    def _isolate_checkpoint_for_extraction_settings(
        self,
        extraction_method: ExtractionMethod,
        engine: ImageExtractionEngine,
        failure_policy: OcrFailurePolicy,
    ) -> None:
        signature = self._extraction_signature(
            extraction_method,
            engine,
            failure_policy,
        )
        checkpoint_signature = self._checkpoint.get("extraction_signature")
        if checkpoint_signature == signature:
            return
        # 兼容尚未写入 signature 的旧 AI 检查点。
        if (
            checkpoint_signature is None
            and engine == ImageExtractionEngine.AI
            and self._checkpoint.get("extraction_method", ExtractionMethod.DIRECT_JSON.value)
            == extraction_method.value
        ):
            self._checkpoint["extraction_signature"] = signature
            return
        long_image_results = self._checkpoint.get("long_image_results")
        self._checkpoint = {
            "long_image_results": long_image_results,
            "extraction_signature": signature,
        } if isinstance(long_image_results, list) else {"extraction_signature": signature}

    def _extraction_signature(
        self,
        extraction_method: ExtractionMethod,
        engine: ImageExtractionEngine,
        failure_policy: OcrFailurePolicy,
    ) -> dict[str, object]:
        """生成识图缓存的完整签名，读写检查点必须使用同一格式。"""
        return {
            "extraction_method": extraction_method.value,
            "image_extraction_engine": engine.value,
            "ocr_failure_policy": failure_policy.value,
            "image_model_settings": self._model_settings().image_extraction.model_dump(),
        }

    def _invalidate_extraction_dependents(self) -> None:
        """逐图提示词变化后，后续合并结果不能复用旧原路径。"""
        for key in (
            "merged_by_category", "merge_ordering_by_category",
            "converted_add_fields_by_category", "merge_batches",
            "stage_one_by_category", "stage_one_trace_by_category",
            "stage_two_by_category", "final_mappings_by_category",
            "traceability_ledger_by_category", "traceability_reports",
            "unified_merge_progress",
        ):
            self._checkpoint.pop(key, None)

    def _build_markdown_artifact(
        self,
        extraction_targets: list[tuple[str, str]],
        extraction_checkpoint: dict,
    ) -> Path:
        return build_markdown_artifact(
            self.task_id,
            extraction_targets,
            extraction_checkpoint,
        )

    def _isolate_checkpoint_for_extraction_method(
        self,
        extraction_method: ExtractionMethod,
    ) -> None:
        """切换提取方式时仅保留与方式无关的长图处理结果。"""
        checkpoint_method = self._checkpoint.get(
            "extraction_method",
            ExtractionMethod.DIRECT_JSON.value,
        )
        if checkpoint_method == extraction_method.value:
            return
        long_image_results = self._checkpoint.get("long_image_results")
        self._checkpoint = {
            "long_image_results": long_image_results,
        } if isinstance(long_image_results, list) else {}
    
    async def run(self):
        """执行任务"""
        try:
            self.task = self.db.query(Task).filter(Task.id == self.task_id).first()
            if not self.task:
                return
            self._load_checkpoint()

            extraction_method = self._extraction_method()
            self._isolate_checkpoint_for_extraction_method(extraction_method)

            self._raise_if_cancelled()
            
            # ========== Step 1: 图片处理 ==========
            ocr_message = f"开始处理图片（OCR: {settings.OCR_DEVICE}）..."
            self._update_step("image_process", "running", 0, ocr_message)
            self._emit("image_process", ocr_message)
            
            # 读取 SKU 表获取图片路径
            sku_data = self._read_sku_file()
            self._update_step_progress("image_process", 10, f"已读取 {len(sku_data)} 条 SKU 数据")
            sku_data = self._resolve_lark_image_paths(sku_data)
            self._update_step_progress("image_process", 20, f"已解析 {len(sku_data)} 个图片来源")

            processor = self._create_image_processor(self._locator_ocr_concurrency())
            cached_image_results = self._checkpoint.get("long_image_results")
            if isinstance(cached_image_results, list) and cached_image_results:
                long_image_results = cached_image_results
                self._update_step_progress(
                    "image_process", 95, "已复用上次成功处理的参数长图"
                )
            else:
                long_image_results = processor.process_sku_list(
                    sku_data,
                    progress_callback=lambda fraction, message: self._update_step_progress(
                        "image_process",
                        20 + fraction * 75,
                        message,
                    ),
                    activity_callback=lambda activity: self._emit_activity({
                        "step": "image_process",
                        **activity,
                    }),
                )
                self._save_checkpoint(
                    stage="extract",
                    long_image_results=long_image_results,
                )
            long_images = processor.get_long_images(long_image_results)
            if not long_images:
                errors = [
                    str(result.get("error"))
                    for result in long_image_results
                    if result.get("error")
                ]
                detail = "；".join(errors[:3]) or "SKU 表中没有可处理的图片"
                raise ValueError(f"未获取到参数长图：{detail}")

            self._raise_if_cancelled()

            self._update_step("image_process", "completed", 100, f"处理完成，获取 {len(long_images)} 张长图")
            self._emit("image_process", f"处理完成，获取 {len(long_images)} 张长图")

            # ========== Step 2: 大模型提取参数 ==========
            self._update_step("extract", "running", 0, "开始提取参数...")
            self._emit("extract", "开始提取参数...")

            image_settings = self._model_settings().image_extraction
            schema_settings = self._model_settings().schema_classification
            extractor = ParameterExtractor(
                model=image_settings.model,
                enable_thinking=image_settings.thinking_enabled,
                temperature=image_settings.temperature,
                extraction_method=extraction_method,
            )
            schema_extractor = ParameterExtractor(
                model=schema_settings.model,
                enable_thinking=schema_settings.thinking_enabled,
                temperature=schema_settings.temperature,
            )
            image_concurrency = self._image_concurrency()

            image_targets = [
                result for result in long_image_results if result.get("long_image_path")
            ]
            extraction_targets = [
                (
                    result["long_image_path"],
                    str(result.get("category") or "未分类").strip() or "未分类",
                )
                for result in image_targets
            ]
            category_scopes = [
                mapping_category_scope(self.db, result) for result in image_targets
            ]
            prompt_signatures = [
                extractor.prompt_signature(category, scope)
                for (_, category), scope in zip(extraction_targets, category_scopes, strict=True)
            ]
            self._raise_if_cancelled()
            self._emit(
                "extract",
                f"待提取 {len(extraction_targets)} 张长图，任务最大并发数 "
                f"{image_concurrency}，同模型请求最小发起间隔 "
                f"{settings.LLM_REQUEST_START_INTERVAL_MS} 毫秒；单张图总等待上限 "
                f"{settings.DASHSCOPE_TOTAL_TIMEOUT} 秒，最多重试 "
                f"{settings.DASHSCOPE_MAX_RETRIES} 次；四层结构异常最多自动纠错 "
                f"{settings.DASHSCOPE_STRUCTURE_MAX_RETRIES} 次",
            )
            extraction_checkpoint = self._checkpoint.get("extractions")
            extraction_checkpoint = (
                extraction_checkpoint if isinstance(extraction_checkpoint, dict) else {}
            )
            if any(
                isinstance(extraction_checkpoint.get(str(index)), dict)
                and extraction_checkpoint[str(index)].get("status") == "completed"
                and not reusable_extraction(extraction_checkpoint[str(index)], prompt_signatures[index])
                for index in range(len(extraction_targets))
            ):
                self._invalidate_extraction_dependents()
            completed_images = sum(
                1
                for index in range(len(extraction_targets))
                if reusable_extraction(extraction_checkpoint.get(str(index)), prompt_signatures[index])
            )
            pending_indexes = [
                index
                for index in range(len(extraction_targets))
                if not reusable_extraction(extraction_checkpoint.get(str(index)), prompt_signatures[index])
            ]

            async def on_extract_progress(
                index: int,
                total: int,
                event: str,
                detail: str,
            ) -> None:
                nonlocal completed_images
                image_label = f"图片 {index + 1}/{total}"
                if event == "completed":
                    completed_images += 1
                    progress = 5 + 90 * completed_images / max(total, 1)
                    message = f"{image_label} 提取完成，已完成 {completed_images}/{total}"
                elif event == "retry":
                    progress = 5 + 90 * completed_images / max(total, 1)
                    message = f"{image_label} {detail}"
                elif event == "failed":
                    progress = 5 + 90 * completed_images / max(total, 1)
                    message = f"{image_label} 提取失败：{detail}"
                else:
                    progress = max(1, 5 + 90 * completed_images / max(total, 1))
                    message = f"{image_label} {detail}（单张总等待上限 {settings.DASHSCOPE_TOTAL_TIMEOUT} 秒）"
                self._update_step_progress("extract", progress, message)
                self._emit("extract", message)
                if event.startswith("llm_request_") or event.startswith("ocr_"):
                    kind = "llm" if event.startswith("llm_request_") else "ocr"
                    phase = event.removeprefix("llm_request_").removeprefix("ocr_")
                    self._emit_activity({
                        "kind": kind,
                        "scope": "parameter_extraction",
                        "phase": phase,
                        "step": "extract",
                        "image_name": Path(extraction_targets[index][0]).name,
                        "current": index + 1,
                        "total": total,
                        "message": detail,
                    })

            if pending_indexes:
                pending_targets = [extraction_targets[index] for index in pending_indexes]

                async def on_pending_extract_progress(
                    index: int,
                    total: int,
                    event: str,
                    detail: str,
                ) -> None:
                    await on_extract_progress(
                        pending_indexes[index], len(extraction_targets), event, detail
                    )

                pending_results = await extractor.extract_many(
                    pending_targets,
                    category_scopes=[category_scopes[index] for index in pending_indexes],
                    max_concurrency=image_concurrency,
                    return_exceptions=True,
                    on_progress=on_pending_extract_progress,
                    include_raw=extraction_method == ExtractionMethod.MARKDOWN,
                )
                failed_images: list[str] = []
                for index, result in zip(pending_indexes, pending_results):
                    if isinstance(result, BaseException):
                        extraction_checkpoint[str(index)] = {
                            "status": "failed",
                            "error": str(result),
                        }
                        failed_images.append(f"图片 {index + 1}: {result}")
                    else:
                        if isinstance(result, ExtractionOutput):
                            parameters = result.parameters
                            raw_markdown = result.markdown
                        else:
                            parameters = result
                            raw_markdown = None
                        extraction_checkpoint[str(index)] = {
                            "status": "completed",
                            "parameters": [item.model_dump() for item in parameters],
                            "prompt_signature": prompt_signatures[index],
                        }
                        if extraction_method == ExtractionMethod.MARKDOWN:
                            extraction_checkpoint[str(index)]["markdown"] = (
                                raw_markdown if isinstance(raw_markdown, str) else ""
                            )
                    self._save_checkpoint(
                        stage="extract",
                        extraction_method=extraction_method.value,
                        extractions=extraction_checkpoint,
                    )
                if failed_images:
                    raise ValueError("；".join(failed_images[:3]))

            self._raise_if_cancelled()
            all_parameters: list[Parameter] = []
            parameters_by_category: dict[str, list[Parameter]] = {}
            extraction_results: list[list[Parameter]] = []
            extraction_sources: list[dict] = []
            extractions_by_category: dict[str, list[tuple[list[Parameter], dict]]] = {}
            for index, (image_path, category) in enumerate(extraction_targets):
                entry = extraction_checkpoint.get(str(index), {})
                params = self._restore_parameters(entry.get("parameters"))
                all_parameters.extend(params)
                parameters_by_category.setdefault(category, []).extend(params)
                source = {
                    "image_index": index + 1,
                    "image_path": image_path,
                    "category": category,
                }
                extraction_results.append(params)
                extraction_sources.append(source)
                extractions_by_category.setdefault(category, []).append((params, source))
            
            self._update_step("extract", "completed", 100, f"提取完成，共 {len(all_parameters)} 个参数")
            self._emit("extract", f"提取完成，共 {len(all_parameters)} 个参数")
            markdown_artifact: Path | None = None
            if extraction_method == ExtractionMethod.MARKDOWN:
                markdown_artifact = self._build_markdown_artifact(
                    extraction_targets,
                    extraction_checkpoint,
                )
            self._save_checkpoint(
                stage="merge",
                extraction_method=extraction_method.value,
                extractions=extraction_checkpoint,
            )
            
            # ========== Step 3: 合并参数 ==========
            self._update_step("merge", "running", 0, "开始合并参数...")
            self._emit("merge", "开始合并参数...")
            
            merger = Merger()
            
            add_path = Path(self.task.add_field_file) if self.task.add_field_file else None
            directory_mode = bool(add_path and add_path.is_dir())
            merged_by_category: dict[str, list[Parameter]] = {}
            merge_cache_current = self._merge_cache_is_current()
            merged_checkpoint = (
                self._checkpoint.get("merged_by_category") if merge_cache_current else {}
            )
            merged_checkpoint = (
                merged_checkpoint if isinstance(merged_checkpoint, dict) else {}
            )
            ordering_checkpoint = (
                self._checkpoint.get("merge_ordering_by_category")
                if merge_cache_current
                else {}
            )
            ordering_checkpoint = (
                ordering_checkpoint if isinstance(ordering_checkpoint, dict) else {}
            )
            merge_ordering_by_category: dict[str, dict] = {}
            merge_ordering: dict = {}
            if directory_mode:
                sku_categories = self._ordered_categories(sku_data)
                add_fields_by_category = self._read_add_field_directory(sku_categories)
                add_field_count = sum(len(rows) for rows in add_fields_by_category.values())
                self._update_step_progress(
                    "merge",
                    35,
                    f"已匹配 {len(add_fields_by_category)} 个分类、{add_field_count} 条新增参数",
                )
                for category, add_fields in add_fields_by_category.items():
                    converted_by_category = self._checkpoint.get(
                        "converted_add_fields_by_category", {}
                    )
                    converted_by_category = (
                        converted_by_category
                        if isinstance(converted_by_category, dict)
                        else {}
                    )
                    cached_parameters = self._restore_parameters(
                        merged_checkpoint.get(category)
                    )
                    cached_converted = converted_by_category.get(category)
                    if (
                        category in merged_checkpoint
                        and category in ordering_checkpoint
                        and isinstance(cached_converted, list)
                    ):
                        self._rewrite_add_field_workbook(
                            self._find_add_field_path(add_path, category),
                            cached_converted,
                        )
                        merged_by_category[category] = cached_parameters
                        merge_ordering_by_category[category] = ordering_checkpoint[category]
                        continue
                    classified_add_fields = await schema_extractor.classify_additional_parameters(
                        add_fields,
                        parameters_by_category.get(category, []),
                    )
                    converted_add_fields = self._normalize_add_field_rows(
                        merger, classified_add_fields
                    )
                    self._rewrite_add_field_workbook(
                        self._find_add_field_path(add_path, category),
                        converted_add_fields,
                    )
                    category_extractions = extractions_by_category.get(category, [])
                    merged_parameters, ordering = merger.merge_ranked(
                        [parameters for parameters, _ in category_extractions],
                        classified_add_fields,
                        [source for _, source in category_extractions],
                    )
                    merged_by_category[category] = merged_parameters
                    merge_ordering_by_category[category] = ordering
                    merged_checkpoint[category] = [
                        parameter.model_dump()
                        for parameter in merged_by_category[category]
                    ]
                    ordering_checkpoint[category] = ordering
                    converted_by_category[category] = converted_add_fields
                    self._save_checkpoint(
                        stage="merge",
                        merge_order_version=MERGE_ORDER_VERSION,
                        merged_by_category=merged_checkpoint,
                        merge_ordering_by_category=ordering_checkpoint,
                        converted_add_fields_by_category=converted_by_category,
                    )
                merged_params = [
                    parameter
                    for parameters in merged_by_category.values()
                    for parameter in parameters
                ]
            else:
                cached_parameters = self._restore_parameters(
                    self._checkpoint.get("merged_params")
                )
                cached_ordering = self._checkpoint.get("merge_ordering")
                if (
                    merge_cache_current
                    and "merged_params" in self._checkpoint
                    and isinstance(cached_ordering, dict)
                    and isinstance(self._checkpoint.get("converted_add_fields"), list)
                ):
                    if add_path:
                        self._rewrite_add_field_workbook(
                            add_path,
                            self._checkpoint["converted_add_fields"],
                        )
                    merged_params = cached_parameters
                    merge_ordering = cached_ordering
                    self._update_step_progress("merge", 90, "已复用上次成功合并的参数")
                else:
                    add_fields = self._read_add_field_file()
                    self._update_step_progress("merge", 35, f"已读取 {len(add_fields)} 条新增字段")
                    classified_add_fields = await schema_extractor.classify_additional_parameters(
                        add_fields,
                        all_parameters,
                    )
                    converted_add_fields = self._normalize_add_field_rows(
                        merger, classified_add_fields
                    )
                    if add_path:
                        self._rewrite_add_field_workbook(add_path, converted_add_fields)
                    merged_params, merge_ordering = merger.merge_ranked(
                        extraction_results,
                        classified_add_fields,
                        extraction_sources,
                    )
                    self._save_checkpoint(
                        stage="merge",
                        merge_order_version=MERGE_ORDER_VERSION,
                        merged_params=[parameter.model_dump() for parameter in merged_params],
                        merge_ordering=merge_ordering,
                        converted_add_fields=converted_add_fields,
                    )
            self._update_step_progress("merge", 90, f"已合并 {len(merged_params)} 个参数")

            self._raise_if_cancelled()
            
            self._update_step("merge", "completed", 100, f"合并完成，共 {len(merged_params)} 个参数")
            self._emit("merge", f"合并完成，共 {len(merged_params)} 个参数")
            self._save_checkpoint(
                stage="generate_review",
                merge_order_version=MERGE_ORDER_VERSION,
                merged_params=[parameter.model_dump() for parameter in merged_params],
                merged_by_category={
                    category: [parameter.model_dump() for parameter in parameters]
                    for category, parameters in merged_by_category.items()
                },
                merge_ordering=merge_ordering,
                merge_ordering_by_category=merge_ordering_by_category,
            )
            
            # ========== Step 4: 生成审核表 ==========
            self._update_step("generate_review", "running", 0, "开始生成审核表...")
            self._emit("generate_review", "开始生成审核表...")
            
            review_dir = settings.EXPORTS_DIR / self.task_id
            review_dir.mkdir(parents=True, exist_ok=True)
            review_files: list[Path] = []
            if directory_mode:
                archive_filename = Path(
                    build_review_filename([], f"{self.task.name}_审核表")
                ).with_suffix(".zip").name
                review_file, review_files = self._generate_review_zip(
                    merged_by_category,
                    review_dir,
                    archive_filename,
                )
                self._update_step_progress(
                    "generate_review",
                    90,
                    f"已打包 {len(review_files)} 份审核表",
                )
            else:
                review_file = review_dir / build_review_filename(
                    (row.get("分类") or row.get("一级") for row in sku_data),
                    self.task.name,
                )
                self._update_step_progress("generate_review", 20, "正在写入审核表...")
                self._generate_review_excel(merged_params, review_file)
                review_files = [review_file]
                self._update_step_progress("generate_review", 90, "审核表文件写入完成")

            self._raise_if_cancelled()
            
            self.task.review_file = str(review_file)
            result_data = {
                "parameters": [p.model_dump() for p in merged_params],
                "images": self._build_image_metadata(long_image_results),
                "merge_ordering": (
                    merge_ordering_by_category if directory_mode else merge_ordering
                ),
                "review_artifact_type": "zip" if directory_mode else "xlsx",
                "review_files": [path.name for path in review_files],
                "markdown_artifact_available": bool(
                    markdown_artifact and markdown_artifact.is_file()
                ),
            }
            result_file = settings.TASKS_DIR / f"{self.task_id}_result.json"
            with open(result_file, "w", encoding="utf-8") as f:
                json.dump(result_data, f, ensure_ascii=False, indent=2)
            self.task.result_file = str(result_file)
            complete_message = (
                f"已生成 {len(review_files)} 份审核表并打包: {review_file.name}"
                if directory_mode
                else f"审核表已生成: {review_file.name}"
            )
            self._update_step("generate_review", "completed", 100, complete_message)
            self._emit("generate_review", complete_message)

            # ========== 完成 ==========
            self.task.status = "completed"
            self.task.completed_at = datetime.now()
            self.task.updated_at = datetime.now()
            self.db.commit()
            
            publish_event(self.task_id, {
                "event": "task_complete",
                "data": {
                    "review_file": str(review_file),
                    "review_count": len(review_files),
                    "review_artifact_type": "zip" if directory_mode else "xlsx",
                    "total_params": len(merged_params),
                }
            })

        except TaskCancelled:
            if self.task:
                self.task.status = "cancelled"
                self.task.updated_at = datetime.now()
                self.db.commit()
            publish_event(self.task_id, {
                "event": "task_cancelled",
                "data": {"message": "任务已取消"},
            })
        except Exception as e:
            import sys
            import traceback
            print(f"[TaskExecutor] Step failed: {e}", file=sys.stderr)
            traceback.print_exc(file=sys.stderr)
            self._update_step(
                self.STEPS[len(self._get_completed_steps())],
                "failed",
                error=str(e)
            )
            self.task.status = "failed"
            self.task.updated_at = datetime.now()
            self.db.commit()
            
            publish_event(self.task_id, {
                "event": "task_error",
                "data": {"error": str(e)}
            })
    
    def _get_completed_steps(self) -> list[str]:
        """获取已完成的步骤"""
        completed = self.db.query(TaskStep).filter(
            TaskStep.task_id == self.task_id,
            TaskStep.status == "completed"
        ).all()
        return [s.step for s in completed]

    def _build_image_metadata(self, results: list[dict]) -> list[dict]:
        """构建图片清单；源路径仅供受控图片接口使用。"""
        images: list[dict] = []
        seen_images: set[tuple[str, str]] = set()

        def add_image(
            path_value: Optional[str],
            *,
            kind: str,
            category: str,
            sku: Optional[str],
            label: str,
        ) -> None:
            if not path_value:
                return

            path = Path(path_value).resolve()
            path_key = str(path).casefold()
            image_key = (kind, path_key)
            if image_key in seen_images or not path.is_file():
                return

            try:
                with Image.open(path) as image:
                    width, height = image.size
                    image.verify()
            except (OSError, ValueError):
                return

            seen_images.add(image_key)
            images.append({
                "id": f"image-{len(images) + 1}",
                "kind": kind,
                "category": category,
                "sku": sku,
                "label": label,
                "filename": path.name,
                "width": width,
                "height": height,
                "source_path": str(path),
            })

        for result in results:
            category = str(result.get("category") or "未分类")
            sku = result.get("sku")

            if result.get("processing_mode") == "sku":
                detail_paths = result.get("source_detail_images") or [
                    result.get("original_path")
                ]
                for detail_path in detail_paths:
                    add_image(
                        detail_path,
                        kind="detail",
                        category=category,
                        sku=sku,
                        label="原始详情图",
                    )
                for candidate_path in result.get("detail_images") or []:
                    add_image(
                        candidate_path,
                        kind="parameter",
                        category=category,
                        sku=sku,
                        label="定位参数图",
                    )
                add_image(
                    result.get("long_image_path"),
                    kind="parameter",
                    category=category,
                    sku=sku,
                    label="拼接参数长图",
                )
            else:
                add_image(
                    result.get("long_image_path") or result.get("original_path"),
                    kind="parameter",
                    category=category,
                    sku=sku,
                    label="参数长图",
                )

        return images

    def _resolve_lark_image_paths(self, sku_data: list[dict]) -> list[dict]:
        """为 Excel 中缺少图片路径的 SKU 从飞书表读取图片父目录。"""
        if not self.task or not self.task.lark_url:
            return sku_data

        missing_rows = [
            row for row in sku_data
            if not (row.get("详情图路径") or row.get("参数图路径"))
        ]
        if not missing_rows:
            return sku_data

        client = LarkClient()
        resolved = client.resolve_url(self.task.lark_url)
        base_token = str(resolved.get("base_token") or "")
        selected_table_id = str(
            resolved.get("table_id") or resolved.get("block_id") or ""
        )
        selected_table_name = str(resolved.get("block_name") or "")
        if not base_token:
            raise ValueError("飞书链接未解析出 base_token")

        table_ids = {
            str(table.get("name") or table.get("table_name") or "").strip(): str(
                table.get("table_id") or table.get("id") or ""
            )
            for table in client.list_tables(base_token)
        }
        if selected_table_name and selected_table_id:
            table_ids.setdefault(selected_table_name, selected_table_id)

        enriched: list[dict] = []
        for original_row in sku_data:
            row = dict(original_row)
            if row.get("详情图路径") or row.get("参数图路径"):
                row["_image_source"] = "excel"
                enriched.append(row)
                continue

            category = str(row.get("分类") or row.get("一级") or "").strip()
            sku = str(row.get("sku") or row.get("商品编号") or "").strip()
            table_id = table_ids.get(category)
            if not table_id and category == selected_table_name:
                table_id = selected_table_id
            if not table_id:
                raise ValueError(f"飞书中未找到分类数据表：{category or '未分类'}")
            if not sku:
                raise ValueError(f"分类 {category or '未分类'} 缺少 SKU/商品编号")

            paths = client.read_image_path_field(base_token, table_id, sku)
            if not paths:
                raise ValueError(
                    f"飞书表 {category} 中 SKU {sku} 的主图详情图片路径为空或记录不存在"
                )
            for image_path in paths:
                path_row = dict(row)
                path_row["详情图路径"] = image_path
                path_row["_image_source"] = "lark"
                enriched.append(path_row)
            self._emit(
                "image_process",
                f"已从飞书读取 {category} / {sku} 的 {len(paths)} 个主图详情图片路径",
            )
        return enriched
    
    def _read_sku_file(self) -> list[dict]:
        """读取 SKU 表"""
        if not self.task.sku_file:
            return []
        
        sku_path = Path(self.task.sku_file)
        if not sku_path.exists():
            return []
        
        wb = openpyxl.load_workbook(sku_path)
        ws = wb.active
        
        # 获取表头
        headers = [cell.value for cell in ws[1]]
        
        # 读取数据
        data = []
        for row in ws.iter_rows(min_row=2, values_only=True):
            if row[0] is None:
                continue
            row_dict = dict(zip(headers, row))
            data.append(row_dict)
        
        return data

    @staticmethod
    def _ordered_categories(sku_data: list[dict]) -> list[str]:
        """按 SKU 表首次出现顺序返回去重后的有效分类。"""
        categories: list[str] = []
        seen: set[str] = set()
        for row in sku_data:
            category = str(row.get("分类") or row.get("一级") or "").strip()
            if category and category not in seen:
                seen.add(category)
                categories.append(category)
        return categories

    def _read_add_field_directory(
        self,
        sku_categories: list[str],
    ) -> dict[str, list[dict]]:
        """读取与 SKU 分类精确匹配的“分类-新增参数.xlsx”文件。"""
        if not self.task or not self.task.add_field_file:
            return {}
        directory = Path(self.task.add_field_file)
        if not directory.is_dir():
            return {}

        category_set = set(sku_categories)
        matched: dict[str, list[dict]] = {}
        for path in sorted(directory.iterdir(), key=lambda item: item.name.casefold()):
            if not path.is_file():
                continue
            match = ADD_FIELD_FILENAME_PATTERN.fullmatch(path.name)
            if not match:
                raise ValueError(
                    f"新增参数目录文件名必须为“分类-新增参数.xlsx”: {path.name}"
                )
            category = match.group(1).strip()
            if category not in category_set:
                continue
            if category in matched:
                raise ValueError(f"分类 {category} 存在重复新增参数表")
            matched[category] = self._read_excel_rows(path)

        if not matched:
            available = "、".join(sku_categories) or "无有效分类"
            raise ValueError(
                "新增参数目录中没有与典型 SKU 表分类匹配的文件；"
                f"SKU 分类为: {available}"
            )
        return {
            category: matched[category]
            for category in sku_categories
            if category in matched
        }

    @staticmethod
    def _find_add_field_path(directory: Path, category: str) -> Path:
        """返回分类实际匹配的原文件路径，避免重建文件名破坏空格等细节。"""
        matches = [
            path
            for path in directory.iterdir()
            if path.is_file()
            and (match := ADD_FIELD_FILENAME_PATTERN.fullmatch(path.name)) is not None
            and match.group(1).strip() == category
        ]
        if len(matches) != 1:
            raise ValueError(f"分类 {category} 的新增参数表数量不是 1: {len(matches)}")
        return matches[0]

    @staticmethod
    def _read_excel_rows(path: Path) -> list[dict]:
        """读取 Excel 活动工作表中的非空数据行。"""
        workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
        try:
            worksheet = workbook.active
            headers = [cell.value for cell in worksheet[1]]
            return [
                dict(zip(headers, row))
                for row in worksheet.iter_rows(min_row=2, values_only=True)
                # 新增参数表允许“一级”留空，后续由模型映射到已提取的一级目录。
                # 因此应跳过纯空白行，而不能以第一列是否有值作为有效行条件。
                if row and any(
                    cell is not None and str(cell).strip()
                    for cell in row
                )
            ]
        finally:
            workbook.close()
    
    def _read_add_field_file(self) -> list[dict]:
        """读取新增字段表"""
        if not self.task.add_field_file:
            return []
        
        add_path = Path(self.task.add_field_file)
        if not add_path.exists():
            return []
        
        if add_path.is_dir():
            return []
        return self._read_excel_rows(add_path)

    @staticmethod
    def _normalize_add_field_rows(merger: Merger, rows: list[dict]) -> list[dict]:
        """使用与合并完全相同的规则生成可回写的新增参数行。"""
        return [
            {
                key: value
                for key, value in merger._normalize_additional_parameter(row)
                .model_dump()
                .items()
                if key in {"一级", "二级", "参数名称", "参数值"}
            }
            for row in rows
        ]

    @staticmethod
    def _rewrite_add_field_workbook(path: Path, rows: list[dict]) -> None:
        """保留工作簿结构和样式，仅原子回写活动表的四个标准数据列。"""
        required_headers = ["一级", "二级", "参数名称", "参数值"]
        if not path or not path.is_file():
            raise ValueError(f"新增参数表不存在: {path}")

        workbook = openpyxl.load_workbook(path)
        temp_path: Optional[Path] = None
        try:
            worksheet = workbook.active
            headers = [cell.value for cell in worksheet[1]]
            missing = [header for header in required_headers if header not in headers]
            if missing:
                raise ValueError(
                    f"新增参数表 {path.name} 缺少必填列: {', '.join(missing)}"
                )
            if len(set(headers)) != len(headers):
                raise ValueError(f"新增参数表 {path.name} 包含重复表头")
            data_row_indexes = [
                row_index
                for row_index in range(2, worksheet.max_row + 1)
                if any(
                    worksheet.cell(row=row_index, column=column_index).value is not None
                    and str(worksheet.cell(row=row_index, column=column_index).value).strip()
                    for column_index in range(1, worksheet.max_column + 1)
                )
            ]
            if len(data_row_indexes) != len(rows):
                raise ValueError(
                    f"新增参数表 {path.name} 数据行数在处理期间发生变化："
                    f"当前 {len(data_row_indexes)} 行，转换结果 {len(rows)} 行"
                )

            columns = {header: headers.index(header) + 1 for header in required_headers}
            for row_index, row in zip(data_row_indexes, rows, strict=True):
                for header, column_index in columns.items():
                    worksheet.cell(row=row_index, column=column_index).value = row.get(header, "")

            with tempfile.NamedTemporaryFile(
                suffix=".xlsx",
                prefix=f".{path.stem}_",
                dir=path.parent,
                delete=False,
            ) as temporary:
                temp_path = Path(temporary.name)
            workbook.save(temp_path)
            workbook.close()
            temp_path.replace(path)
            temp_path = None
        finally:
            workbook.close()
            if temp_path and temp_path.exists():
                temp_path.unlink()
    
    def _generate_review_excel(self, parameters: list[Parameter], output_path: Path):
        """生成审核 Excel"""
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "审核表"
        
        # 表头
        headers = ["一级", "二级", "参数名称", "参数值", "是否新增", "人工保留"]
        ws.append(headers)
        
        # 设置表头样式
        header_fill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
        header_font = Font(color="FFFFFF", bold=True)
        for cell in ws[1]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center")
        
        # 写入数据
        for param in parameters:
            row = [
                param.一级,
                param.二级,
                param.参数名称,
                param.参数值,
                bool(param.是否新增),
                bool(param.人工保留),
            ]
            ws.append(row)
        
        # 调整列宽
        column_widths = [15, 15, 20, 30, 10, 10]
        for i, width in enumerate(column_widths, 1):
            ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = width
        
        wb.save(output_path)
        wb.close()

    def _generate_review_zip(
        self,
        grouped_parameters: dict[str, list[Parameter]],
        output_dir: Path,
        archive_filename: str,
    ) -> tuple[Path, list[Path]]:
        """按分类生成审核表并打包为 ZIP。"""
        if not grouped_parameters:
            raise ValueError("没有可生成的分类审核表")

        review_files: list[Path] = []
        used_names: set[str] = set()
        for category, parameters in grouped_parameters.items():
            filename = build_review_filename([category])
            key = filename.casefold()
            if key in used_names:
                raise ValueError(f"分类生成了重复审核表文件名: {filename}")
            used_names.add(key)
            review_path = output_dir / filename
            self._generate_review_excel(parameters, review_path)
            review_files.append(review_path)

        archive_path = output_dir / archive_filename
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for review_path in review_files:
                archive.write(review_path, arcname=review_path.name)
        return archive_path, review_files
