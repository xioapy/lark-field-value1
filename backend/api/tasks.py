"""
任务管理 API
"""
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Body, File, UploadFile, Query
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
from sqlalchemy.exc import OperationalError
from typing import Annotated, Optional
from datetime import datetime
import json
import hashlib
import shutil
import uuid
from pathlib import Path
import asyncio

from database import SessionLocal, get_db
from schemas.task import ProductDetailDraft, ProductDetailPreflightCache, Task, TaskStep, TaskConfigSnapshot
from models.task import (
    TaskCreate, TaskResponse, TaskListResponse, 
    ExtractionMethod, ImageExtractionEngine, OcrFailurePolicy,
    ManualSkuRerunRequest, ManualSkuRerunPreflightResponse, ManualBatchRerunRequest,
    FieldImageRescanRequest, FieldImageIgnoreRequest,
    SkuRerunRequest, SkuRerunPreflightResponse, TaskPreflightRequest, TaskPreflightResponse,
    ValueReviewDraftUpdate, ValueReviewCompleteRequest,
    TaskStatus, TaskType, ModelSettings,
    MappingReviewFocusedSuggestionRequest, MappingReviewPreReplaceRequest,
    MappingReviewFocusedSuggestionResponse, MappingReviewPreReplaceResponse,
)
from config import settings
from llm_config import (
    DEFAULT_SCHEMA_MODEL,
    JSON_SCHEMA_MODELS,
    normalize_model,
    normalize_schema_model,
)
from api.sse import publish_event
from features.review_data.review_naming import (
    sanitize_uploaded_review_archive_filename,
    sanitize_uploaded_review_filename,
)
from features.review_data.review_artifacts import (
    extract_review_zip,
    save_review_files,
    validate_review_workbook,
)
from features.lark_sync.syncer import is_review_row_retained
from features.workflow.task_preflight_service import preflight_task, validate_baseline_selection
from features.field_review.mapping_review_v5_service import (
    complete_mapping_review,
    load_mapping_review,
    open_mapping_review_occurrence,
    focused_mapping_review_suggestions,
    focused_feishu_field_suggestions,
    preview_pre_replace,
    recalculate_mapping_review,
    rebase_mapping_review,
    preview_mapping_collisions,
    reopen_mapping_review,
    save_mapping_review_draft,
    sort_mapping_review_paths,
    mapping_review_v5_path,
)
from features.field_review.similarity_group_service import MappingVersionConflict
from features.field_review.ai_mapping_recommendation_service import (
    RecommendationConflict, apply_task_recommendations,
    generate_task_recommendations, get_task_recommendations,
)
from features.field_review.codex_app_server_client import CodexRecommendationError
from features.value_fill.fill_markdown_resume_service import (
    create_fill_sku_rerun_task,
    create_fill_markdown_resume_task,
    preview_fill_markdown_resume,
)
from features.workflow.sku_rerun_service import (
    preflight_fill_manual_sku_rerun as preflight_fill_manual_sku_rerun_service,
    preflight_fill_sku_rerun,
    resolve_manual_sku_rerun_images,
    resolve_manual_batch_images,
)
from features.shared.parameter_matcher import normalize_sku
from features.value_fill.fill_value_review_service import (
    ValueReviewRevisionConflict, complete_value_review, load_value_review,
    save_value_review, value_review_path, value_review_response,
)

router = APIRouter(prefix="/api/tasks", tags=["tasks"])

FILL_PARAMETER_STEPS = [
    "read_records",
    "image_process",
    "extract",
    "review_mappings",
    "prepare_fields",
    "fill_values",
    "fill_empty_values",
    "generate_fill_log",
]
SKU_FIELD_REVIEW_STEPS = [
    "read_records", "image_process", "extract", "review_mappings",
    "review_order", "generate_artifacts",
]
PRODUCT_DETAIL_STEPS = ["read_records", "freeze_snapshot", "render_images", "package_archive"]
PRODUCT_DETAIL_VISUAL_STEPS = [
    "read_records", "locate_long_images", "extract_visuals", "review_pilot",
    "write_attachments", "render_images", "evaluate_images", "expand_full",
]
ADDITIONAL_FIELD_REVIEW_STEPS = [
    "read_import", "review_mappings", "merge_additional", "generate_artifacts",
]
IMPORT_FILL_STEPS = ["read_import", "prepare_fields", "apply_field_colors", "fill_values", "fill_empty_values"]


def _model_settings_from_snapshot(task: Task, config_data: dict) -> ModelSettings:
    """新任务读取完整快照，旧任务从保留的模型字段构造兼容设置。"""
    raw = config_data.get("model_settings")
    if isinstance(raw, dict):
        return ModelSettings.model_validate(raw)
    return ModelSettings.from_legacy(
        model=task.model,
        schema_model=config_data.get("schema_model", DEFAULT_SCHEMA_MODEL),
        merge_model=config_data.get("merge_model", settings.DEFAULT_MERGE_MODEL),
        merge_thinking_enabled=bool(config_data.get("merge_thinking_enabled", True)),
    )


RETAINED_REVIEW_REQUIRED_FIELDS = [
    "一级",
    "二级",
    "参数名称",
]


def _is_blank_review_value(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def validate_retained_review_rows(
    headers: list[object],
    rows: list[tuple[object, ...]],
) -> None:
    """校验人工保留为 TRUE、即将创建飞书字段的审核行。"""
    for row_number, row in enumerate(rows, start=2):
        values = dict(zip(headers, row))
        if not is_review_row_retained(values.get("人工保留")):
            continue
        missing = [
            field
            for field in RETAINED_REVIEW_REQUIRED_FIELDS
            if _is_blank_review_value(values.get(field))
        ]
        if missing:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"审核表第 {row_number} 行将创建飞书字段，"
                    f"但缺少必填字段: {', '.join(missing)}"
                ),
            )


def _set_task_review_input(
    task: Task,
    review_path: Path,
    db: Session,
) -> None:
    task.review_file = str(review_path)
    task.updated_at = datetime.now()
    db.commit()


def execute_task_background(task_id: str) -> None:
    """在线程池中执行任务，并使用独立于请求生命周期的数据库会话。"""
    from features.workflow.task_executor import TaskExecutor
    from features.workflow.task_executor_v2 import TaskExecutorV2

    db = SessionLocal()
    try:
        snapshot = (
            db.query(TaskConfigSnapshot).filter(
                TaskConfigSnapshot.task_id == task_id
            ).first()
            if hasattr(db, "query")
            else None
        )
        config_data = json.loads(snapshot.config_json or "{}") if snapshot else {}
        task_type = snapshot.task_type if snapshot else TaskType.EXTRACT_REVIEW.value
        if task_type == TaskType.PRODUCT_DETAIL_GENERATION.value:
            db.close()
            from features.product_detail.product_detail_service import run_generation_task
            run_generation_task(task_id)
            return
        if task_type == TaskType.FILL_PARAMETERS.value and config_data.get("rerun_by_skus"):
            db.close()
            from features.value_fill.fill_parameter_executor import FillParameterExecutor
            asyncio.run(FillParameterExecutor(task_id).run())
            return
        if task_type in {
            TaskType.SKU_FIELD_REVIEW.value,
            TaskType.ADDITIONAL_FIELD_REVIEW.value,
        } or (
            task_type == TaskType.FILL_PARAMETERS.value
            and int(config_data.get("field_workflow_version", 0)) >= 1
        ):
            db.close()
            from features.workflow.field_workflow_executor import FieldWorkflowExecutor
            asyncio.run(FieldWorkflowExecutor(task_id).run())
            return
        executor_class = TaskExecutorV2 if int(config_data.get("pipeline_version", 1)) >= 2 else TaskExecutor
        asyncio.run(executor_class(db, task_id).run())
    finally:
        db.close()


def execute_fill_task_background(task_id: str) -> None:
    """在线程池中运行填写任务，避免图片处理阻塞 ASGI 事件循环。"""
    from features.value_fill.fill_parameter_executor import FillParameterExecutor

    asyncio.run(FillParameterExecutor(task_id).run())


def _resume_task_after_mapping_review(
    task: Task,
    background_tasks: BackgroundTasks,
    db: Session,
    *,
    message: str,
) -> None:
    """统一恢复映射审核后的任务，避免审核文件与任务状态分叉。"""
    mapping_step = db.query(TaskStep).filter(
        TaskStep.task_id == task.id,
        TaskStep.step == "review_mappings",
    ).first()
    if mapping_step and mapping_step.status == "awaiting_review":
        mapping_step.status = "running"
        mapping_step.progress = 0
        mapping_step.message = "正在应用已确认的字段映射"
        mapping_step.error = None
    task.status = TaskStatus.RUNNING.value
    task.updated_at = datetime.now()
    db.commit()
    snapshot = db.query(TaskConfigSnapshot).filter(
        TaskConfigSnapshot.task_id == task.id
    ).first()
    if snapshot and snapshot.task_type == TaskType.FILL_PARAMETERS.value:
        background_tasks.add_task(execute_fill_task_background, task.id)
    else:
        background_tasks.add_task(execute_task_background, task.id)
    publish_event(task.id, {"event": "task_resumed", "data": {"message": message}})


def _load_task_result(task: Task) -> tuple[Path, dict]:
    """读取任务结果并统一处理缺失或损坏的结果文件。"""
    if not task.result_file:
        raise HTTPException(status_code=404, detail="结果文件不存在")

    result_path = Path(task.result_file)
    if not result_path.exists():
        raise HTTPException(status_code=404, detail="结果文件不存在")

    try:
        with open(result_path, "r", encoding="utf-8") as file:
            result = json.load(file)
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=500, detail="结果文件无法读取") from exc

    if not isinstance(result, dict):
        raise HTTPException(status_code=500, detail="结果文件格式错误")
    return result_path, result


def _result_payload_for_response(task: Task) -> dict:
    """详情接口只用产物存在性；结果缺失或损坏时保持兼容。"""
    if not task.result_file:
        return {}
    path = Path(task.result_file)
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _public_image(image: dict) -> dict:
    """移除仅供服务端解析的图片源路径。"""
    return {key: value for key, value in image.items() if key != "source_path"}


def _reject_legacy_task_mapping(task_id: str) -> None:
    """旧任务级规则无法安全迁移，必须重新创建任务。"""
    if (settings.TASKS_DIR / f"{task_id}_task_mappings.json").is_file():
        raise HTTPException(
            status_code=409,
            detail="该任务包含已废弃的任务映射，无法继续执行；请重新创建或重跑任务。",
        )


def _task_next_action(
    task_status: str,
    *,
    mapping_review: dict | None,
    order_review: dict | None,
    value_review: dict | None,
) -> str:
    """将任务状态与审核产物折叠为唯一、可导航的下一动作。"""
    if task_status == TaskStatus.PENDING.value:
        return "start"
    if task_status == TaskStatus.RUNNING.value:
        return "running"
    if task_status == TaskStatus.COMPLETED.value:
        return "completed"
    if task_status == TaskStatus.FAILED.value:
        return "failed"
    if task_status == TaskStatus.CANCELLED.value:
        return "cancelled"
    if task_status != TaskStatus.AWAITING_REVIEW.value:
        return "running"

    # 只把真正 pending 的审核作为下一步；已完成映射仅用于旧任务恢复。
    if (value_review or {}).get("status") == "pending":
        return "value_review"
    if (mapping_review or {}).get("status") == "pending":
        return "mapping_review"
    if (order_review or {}).get("status") == "pending":
        return "order_review"
    if (mapping_review or {}).get("status") == "completed":
        return "mapping_review"
    return "awaiting_review"


def task_to_response(task: Task, db: Session) -> TaskResponse:
    """将数据库模型转换为响应模型"""
    # 加载步骤
    steps = db.query(TaskStep).filter(TaskStep.task_id == task.id).order_by(TaskStep.created_at).all()
    
    step_responses = []
    for step in steps:
        step_responses.append({
            "step": step.step,
            "status": step.status,
            "progress": step.progress,
            "message": step.message or "",
            "error": step.error
        })
    
    try:
        snapshot = db.query(TaskConfigSnapshot).filter(
            TaskConfigSnapshot.task_id == task.id
        ).first()
    except OperationalError:
        # 兼容尚未执行 create_all 的旧 SQLite/轻量测试数据库。
        db.rollback()
        snapshot = None
    task_type = snapshot.task_type if snapshot else TaskType.EXTRACT_REVIEW.value
    config_data = json.loads(snapshot.config_json) if snapshot and snapshot.config_json else {}
    display_name = task.name
    if task_type == TaskType.FILL_PARAMETERS.value and task.name.startswith("填写参数值_"):
        source_id = config_data.get("source_task_id")
        source = db.query(Task).filter(Task.id == source_id).first() if source_id else None
        if source:
            source_snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == source.id).first()
            if source_snapshot and source_snapshot.task_type == TaskType.ADDITIONAL_FIELD_REVIEW.value:
                parent_id = json.loads(source_snapshot.config_json or "{}").get("source_task_id")
                parent = db.query(Task).filter(Task.id == parent_id).first() if parent_id else None
                source = parent or source
            if source.name and source.name not in display_name:
                display_name = f"{source.name}_{display_name}"
    if task_type == TaskType.SKU_FIELD_REVIEW.value:
        response_step_order = SKU_FIELD_REVIEW_STEPS
    elif task_type == TaskType.PRODUCT_DETAIL_BATCH.value:
        response_step_order = []
    elif task_type == TaskType.PRODUCT_DETAIL_GENERATION.value:
        response_step_order = PRODUCT_DETAIL_STEPS
    elif task_type == TaskType.PRODUCT_DETAIL_VISUAL_SYNC.value:
        response_step_order = PRODUCT_DETAIL_VISUAL_STEPS
    elif task_type == TaskType.ADDITIONAL_FIELD_REVIEW.value:
        response_step_order = ADDITIONAL_FIELD_REVIEW_STEPS
    elif task_type == TaskType.FILL_PARAMETERS.value and config_data.get("rerun_by_skus"):
        response_step_order = FILL_PARAMETER_STEPS
    elif task_type == TaskType.FILL_PARAMETERS.value and int(config_data.get("field_workflow_version", 0)) >= 1:
        response_step_order = IMPORT_FILL_STEPS
    else:
        response_step_order = (
            FILL_PARAMETER_STEPS
            if task_type == TaskType.FILL_PARAMETERS.value
            else (
            ["image_process", "extract", "merge_parameters", "generate_review", "sync"]
            if int(config_data.get("pipeline_version", 1)) >= 3
            else (
            ["image_process", "extract", "merge_extracted", "merge_additional", "generate_review", "sync"]
            if int(config_data.get("pipeline_version", 1)) >= 2
            else ["image_process", "extract", "merge", "generate_review", "sync"]
            )
            )
        )
    if task_type == TaskType.FILL_PARAMETERS.value and config_data.get("value_review_required"):
        response_step_order = list(response_step_order)
        if "review_values" not in response_step_order:
            insert_at = response_step_order.index("fill_values") if "fill_values" in response_step_order else len(response_step_order)
            response_step_order.insert(insert_at, "review_values")
    step_order_index = {
        step: index for index, step in enumerate(response_step_order)
    }
    step_responses.sort(
        key=lambda item: step_order_index.get(item["step"], len(step_order_index))
    )
    fill_config = config_data.get("fill_config")
    image_concurrency = int(config_data.get("image_concurrency", 3))
    locator_ocr_concurrency = int(config_data.get("locator_ocr_concurrency", 3))
    stored_schema_model = config_data.get("schema_model")
    if stored_schema_model is None:
        stored_schema_model = (
            task.model if task.model in JSON_SCHEMA_MODELS else DEFAULT_SCHEMA_MODEL
        )
    schema_model = normalize_schema_model(stored_schema_model)
    model_settings = _model_settings_from_snapshot(task, config_data)
    extraction_method = config_data.get(
        "extraction_method",
        ExtractionMethod.DIRECT_JSON.value,
    )
    image_extraction_engine = config_data.get(
        "image_extraction_engine",
        ImageExtractionEngine.AI.value,
    )
    ocr_failure_policy = config_data.get(
        "ocr_failure_policy",
        OcrFailurePolicy.STRICT.value,
    )
    fill_summary = (
        json.loads(snapshot.summary_json)
        if snapshot and snapshot.summary_json
        else None
    )
    if mapping_review_v5_path(task.id).is_file():
        review_payload = load_mapping_review(task.id)
        review_status = review_payload.get("status")
        mapping_review = {
            "phase": review_payload.get("phase"),
            "pending_count": (
                len(review_payload.get("new_paths") or [])
                if review_status == "pending"
                else 0
            ),
            "conflict_count": len(review_payload.get("collisions") or []),
            "mapping_file_available": True,
            "base_version": review_payload.get("base_version"),
            "status": review_status,
        }
    else:
        mapping_review = None
    markdown_resume = (
        preview_fill_markdown_resume(task, snapshot).public_dict()
        if task_type == TaskType.FILL_PARAMETERS.value and int(config_data.get("field_workflow_version", 0)) < 1
        else None
    )
    rerun_config = config_data.get("rerun_by_skus")
    manual_selection = (
        rerun_config.get("manual_image_selection")
        if isinstance(rerun_config, dict)
        else None
    )
    sku_rerun = (
        {
            "source_task_id": str(rerun_config.get("source_task_id") or ""),
            "source_task_name": str(rerun_config.get("source_task_name") or ""),
            "sku_count": len(rerun_config.get("skus") or []),
            "skus": list(rerun_config.get("skus") or []),
            "mode": "manual_image_selection" if isinstance(manual_selection, dict) else "automatic",
            "manual_image_count": int(manual_selection.get("image_count") or len(manual_selection.get("image_paths") or [])) if isinstance(manual_selection, dict) else 0,
            "artifact_update": json.loads(snapshot.summary_json or "{}").get("latest_artifacts") if snapshot else None,
            "parameter_chart_task_id": (config_data.get("parameter_chart_followup") or {}).get("batch_task_id"),
        }
        if isinstance(rerun_config, dict)
        else None
    )
    value_review = None
    if value_review_path(task.id).is_file():
        try:
            value_payload = load_value_review(task.id)
            value_review = {
                **value_review_response(value_payload)["summary"],
                "status": value_payload.get("status"),
                "revision": int(value_payload.get("revision", 0)),
            }
        except ValueError:
            value_review = None

    public_result = _result_payload_for_response(task)
    order_review = None
    if task_type == TaskType.SKU_FIELD_REVIEW.value:
        from features.workflow.field_workflow_executor import order_review_path
        from features.field_review.field_ordering_service import load_order_review
        path = order_review_path(task.id)
        if path.is_file():
            try:
                payload = load_order_review(path)
                order_review = {
                    "status": payload.get("status"),
                    "field_count": len(payload.get("suggested_paths") or []),
                }
            except ValueError:
                order_review = None

    next_action = _task_next_action(
        task.status,
        mapping_review=mapping_review,
        order_review=order_review,
        value_review=value_review,
    )
    if task.status == TaskStatus.AWAITING_REVIEW.value and any(
        step["step"] == "image_process" and step["status"] == "awaiting_review" for step in step_responses
    ):
        next_action = "awaiting_review"

    return TaskResponse(
        id=task.id,
        name=display_name,
        status=TaskStatus(task.status),
        sku_file=task.sku_file,
        add_field_file=task.add_field_file,
        lark_url=task.lark_url,
        result_file=task.result_file,
        review_file=task.review_file,
        created_at=task.created_at,
        updated_at=task.updated_at,
        model=model_settings.image_extraction.model,
        schema_model=model_settings.schema_classification.model,
        extraction_method=extraction_method,
        image_extraction_engine=image_extraction_engine,
        ocr_failure_policy=ocr_failure_policy,
        sku_image_mode=task.sku_image_mode,
        lark_image_mode=task.lark_image_mode,
        image_concurrency=image_concurrency,
        locator_ocr_concurrency=locator_ocr_concurrency,
        task_type=task_type,
        fill_config=fill_config,
        fill_summary=fill_summary,
        mapping_review=mapping_review,
        markdown_resume=markdown_resume,
        sku_rerun=sku_rerun,
        value_review=value_review,
        next_action=next_action,
        fill_log_available=bool(
            snapshot and snapshot.log_file and Path(snapshot.log_file).exists()
        ),
        source_task_id=config_data.get("source_task_id"),
        import_file_available=bool(config_data.get("import_file")),
        order_review=order_review,
        fill_import_available=bool(
            public_result.get("fill_import_artifact")
            and Path(str(public_result["fill_import_artifact"])).is_file()
        ),
        completed_at=task.completed_at,
        steps=step_responses,
        pipeline_version=int(config_data.get("pipeline_version", 1)),
        baseline_by_category=config_data.get("baseline_by_category") or {},
        merge_model=model_settings.merge.model,
        merge_thinking_enabled=model_settings.merge.thinking_enabled,
        merge_reasoning_effort=config_data.get("merge_reasoning_effort", "high"),
        model_settings=model_settings,
    )


@router.post("", response_model=TaskResponse)
def create_task(task_create: TaskCreate, db: Session = Depends(get_db)):
    """创建新任务"""
    effective_lark_url = task_create.lark_url
    if task_create.source_task_id:
        source_task = db.query(Task).filter(Task.id == task_create.source_task_id).first()
        if not source_task:
            raise HTTPException(status_code=400, detail="上游任务不存在")
        if source_task.status != TaskStatus.COMPLETED.value:
            raise HTTPException(status_code=409, detail="上游任务尚未完成")
        source_snapshot = db.query(TaskConfigSnapshot).filter(
            TaskConfigSnapshot.task_id == source_task.id
        ).first()
        source_type = source_snapshot.task_type if source_snapshot else TaskType.EXTRACT_REVIEW.value
        allowed_sources = {
            TaskType.ADDITIONAL_FIELD_REVIEW: {TaskType.SKU_FIELD_REVIEW.value},
            TaskType.FILL_PARAMETERS: {
                TaskType.SKU_FIELD_REVIEW.value,
                TaskType.ADDITIONAL_FIELD_REVIEW.value,
            },
        }
        if task_create.task_type in allowed_sources and source_type not in allowed_sources[task_create.task_type]:
            raise HTTPException(status_code=400, detail="上游任务类型不符合当前阶段")
        effective_lark_url = effective_lark_url or source_task.lark_url
    if (
        not effective_lark_url
        and task_create.import_file
        and task_create.task_type == TaskType.ADDITIONAL_FIELD_REVIEW
    ):
        try:
            from features.review_data.field_import_workbook import read_field_import_workbook
            effective_lark_url = read_field_import_workbook(task_create.import_file).lark_url or None
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
    task = Task(
        name=task_create.name,
        sku_file=task_create.sku_file,
        add_field_file=task_create.add_field_file,
        lark_url=effective_lark_url,
        sku_image_mode=task_create.sku_image_mode.value,
        lark_image_mode=task_create.lark_image_mode.value,
        model=task_create.model_settings.image_extraction.model,
        status="pending"
    )
    db.add(task)
    db.commit()
    db.refresh(task)

    snapshot = TaskConfigSnapshot(
        task_id=task.id,
        task_type=task_create.task_type.value,
        config_json=json.dumps(
            {
                "fill_config": (
                    task_create.fill_config.model_dump(mode="json")
                    if task_create.fill_config
                    else None
                ),
                "import_file": task_create.import_file,
                "source_task_id": task_create.source_task_id,
                "manual_image_skus": task_create.manual_image_skus,
                "image_review_required": task_create.task_type == TaskType.SKU_FIELD_REVIEW,
                "field_workflow_version": (
                    1 if task_create.task_type in {
                        TaskType.SKU_FIELD_REVIEW,
                        TaskType.ADDITIONAL_FIELD_REVIEW,
                    } or (
                        task_create.task_type == TaskType.FILL_PARAMETERS
                        and bool(task_create.import_file or task_create.source_task_id)
                    ) else 0
                ),
                "confidence_threshold": settings.CONFIDENCE_THRESHOLD,
                "image_concurrency": task_create.image_concurrency,
                "locator_ocr_concurrency": task_create.locator_ocr_concurrency,
                "schema_model": task_create.schema_model,
                "extraction_method": task_create.extraction_method.value,
                "image_extraction_engine": task_create.image_extraction_engine.value,
                "ocr_failure_policy": task_create.ocr_failure_policy.value,
                "pipeline_version": task_create.pipeline_version,
                "baseline_by_category": task_create.baseline_by_category,
                "merge_model": task_create.merge_model,
                "merge_thinking_enabled": task_create.merge_thinking_enabled,
                "merge_reasoning_effort": task_create.merge_reasoning_effort,
                "merge_prompt_version": settings.MERGE_PROMPT_VERSION,
                "token_batch_threshold_ratio": settings.MERGE_CONTEXT_THRESHOLD_RATIO,
                "max_skus_per_batch": settings.MERGE_MAX_SKUS_PER_BATCH,
                "model_settings": task_create.model_settings.model_dump(mode="json"),
            },
            ensure_ascii=False,
        ),
    )
    db.add(snapshot)
    
    # 创建初始步骤记录
    if task_create.task_type == TaskType.SKU_FIELD_REVIEW:
        step_keys = SKU_FIELD_REVIEW_STEPS
    elif task_create.task_type == TaskType.ADDITIONAL_FIELD_REVIEW:
        step_keys = ADDITIONAL_FIELD_REVIEW_STEPS
    elif task_create.task_type == TaskType.FILL_PARAMETERS and bool(task_create.import_file or task_create.source_task_id):
        step_keys = IMPORT_FILL_STEPS
    else:
        step_keys = (
            FILL_PARAMETER_STEPS
            if task_create.task_type == TaskType.FILL_PARAMETERS
            else (
            ["image_process", "extract", "merge_parameters", "generate_review", "sync"]
            if task_create.pipeline_version >= 3
            else (
            ["image_process", "extract", "merge_extracted", "merge_additional", "generate_review", "sync"]
            if task_create.pipeline_version >= 2
            else ["image_process", "extract", "merge", "generate_review", "sync"]
            )
            )
        )
    default_steps = [
        TaskStep(task_id=task.id, step=step, status="pending", progress=0)
        for step in step_keys
    ]
    for step in default_steps:
        db.add(step)
    db.commit()
    
    return task_to_response(task, db)


@router.post("/preflight", response_model=TaskPreflightResponse)
def preflight_extract_task(request: TaskPreflightRequest):
    """解析典型 SKU/新增参数输入，返回分类和基准候选。"""
    try:
        return preflight_task(request.sku_file, request.add_field_file)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.get("", response_model=TaskListResponse)
def list_tasks(
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 10,
    status: Optional[str] = None,
    search: Optional[str] = None,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
    db: Session = Depends(get_db)
):
    """获取任务列表"""
    query = db.query(Task)
    
    if status:
        query = query.filter(Task.status == status)
    if search and search.strip():
        query = query.filter(Task.name.ilike(f"%{search.strip()}%"))
    if date_from:
        query = query.filter(Task.created_at >= date_from)
    if date_to:
        query = query.filter(Task.created_at <= date_to)
    
    total = query.count()
    tasks = query.order_by(Task.created_at.desc())\
        .offset((page - 1) * page_size)\
        .limit(page_size)\
        .all()
    
    return TaskListResponse(
        items=[task_to_response(t, db) for t in tasks],
        total=total,
        page=page,
        page_size=page_size
    )


@router.get("/{task_id}", response_model=TaskResponse)
def get_task(task_id: str, db: Session = Depends(get_db)):
    """获取任务详情"""
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    
    return task_to_response(task, db)


@router.delete("/{task_id}")
def delete_task(task_id: str, db: Session = Depends(get_db)):
    """删除任务"""
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    
    # 删除关联文件
    snapshot = db.query(TaskConfigSnapshot).filter(
        TaskConfigSnapshot.task_id == task_id
    ).first()
    for file_path in [
        task.result_file,
        task.review_file,
        # 清理历史任务映射遗留物；新任务不会再生成这些文件。
        str(settings.TASKS_DIR / f"{task_id}_task_mappings.json"),
        str(settings.EXPORTS_DIR / f"{task_id}_当前任务映射审计表.xlsx"),
        str(settings.EXPORTS_DIR / f"{task_id}_映射冲突表.xlsx"),
        str(mapping_review_v5_path(task_id)),
          str(settings.TASKS_DIR / f"{task_id}_pending_fill.json"),
          str(value_review_path(task_id)),
        snapshot.log_file if snapshot else None,
        str(settings.TASKS_DIR / f"{task_id}_checkpoint.json"),
        str(settings.TASKS_DIR / f"{task_id}_sku_contexts.json"),
        str(settings.TASKS_DIR / f"{task_id}_field_order_review.json"),
        str(settings.TASKS_DIR / f"{task_id}_extraction_markdown.zip"),
        str(settings.TASKS_DIR / f"{task_id}_extraction_markdown"),
        str(settings.TASKS_DIR / f"{task_id}_product_detail_snapshot.json"),
        str(settings.TASKS_DIR / f"{task_id}_ocr"),
    ]:
        if file_path:
            path = Path(file_path)
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                shutil.rmtree(path)

    exports_root = settings.EXPORTS_DIR.resolve()
    from features.review_data.field_task_artifacts import field_task_directory
    field_directory = field_task_directory(task).resolve()
    if field_directory.is_relative_to(settings.TASKS_DIR.resolve()) and field_directory.is_dir():
        shutil.rmtree(field_directory)
    task_review_dir = (exports_root / task_id).resolve()
    if task_review_dir.is_relative_to(exports_root) and task_review_dir.is_dir():
        shutil.rmtree(task_review_dir)

    db.query(ProductDetailDraft).filter(ProductDetailDraft.workspace_key == task_id).delete()
    db.query(ProductDetailPreflightCache).filter(ProductDetailPreflightCache.task_id == task_id).delete()
    db.delete(task)
    db.commit()
    
    return {"message": "删除成功"}


@router.post("/{task_id}/run")
def run_task(task_id: str, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """启动任务执行"""
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    
    if task.status != "pending":
        raise HTTPException(
            status_code=409,
            detail=f"只有待执行任务可以启动，当前状态: {task.status}",
        )

    _reject_legacy_task_mapping(task_id)

    snapshot = db.query(TaskConfigSnapshot).filter(
        TaskConfigSnapshot.task_id == task_id
    ).first()
    config_data = json.loads(snapshot.config_json or "{}") if snapshot else {}
    task_type = snapshot.task_type if snapshot else TaskType.EXTRACT_REVIEW.value
    manual_skus = config_data.get("manual_image_skus") or []
    if manual_skus:
        from features.parameter_extraction.field_image_scan import load_image_scan
        scan = load_image_scan(task)
        selected = {normalize_sku(context.get("sku")) for context in scan.get("contexts") or []
                    if str(context.get("record_id")) in (scan.get("manual_selections") or {})}
        missing = [sku for sku in manual_skus if sku not in selected]
        if missing:
            raise HTTPException(status_code=409, detail="请先为这些 SKU 人工选图：" + "、".join(missing))
    if config_data.get("image_extraction_engine") == ImageExtractionEngine.OCR.value:
        from features.parameter_extraction.ocr_extractor import OcrMarkdownExtractor

        try:
            OcrMarkdownExtractor.validate_environment()
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
    if (
        task_type == TaskType.EXTRACT_REVIEW.value
        and int(config_data.get("pipeline_version", 1)) >= 2
    ):
        try:
            preflight = preflight_task(task.sku_file or "", task.add_field_file)
            config_data["baseline_by_category"] = validate_baseline_selection(
                preflight,
                config_data.get("baseline_by_category"),
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        if snapshot:
            snapshot.config_json = json.dumps(config_data, ensure_ascii=False)
    # 更新状态
    task.status = "running"
    task.updated_at = datetime.now()
    db.commit()
    
    # 重置步骤状态
    db.query(TaskStep).filter(TaskStep.task_id == task_id).update({
        TaskStep.status: "pending",
        TaskStep.progress: 0,
        TaskStep.message: "",
        TaskStep.error: None
    })
    db.commit()
    
    # 后台执行
    # Starlette 会把同步 background callable 放入线程池；避免 CPU OCR/文件处理
    # 占用 ASGI 事件循环，同时不要跨线程复用请求的 SQLAlchemy Session。
    if task_type == TaskType.FILL_PARAMETERS.value and int(config_data.get("field_workflow_version", 0)) < 1:
        background_tasks.add_task(execute_fill_task_background, task_id)
    else:
        background_tasks.add_task(execute_task_background, task_id)
    
    return {"message": "任务已启动", "task_id": task_id}


@router.post("/{task_id}/resume-from-markdown", response_model=TaskResponse)
def resume_from_markdown(task_id: str, db: Session = Depends(get_db)):
    """创建一个复用原任务图片 Markdown 的填写续跑子任务。"""
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    _reject_legacy_task_mapping(task_id)
    snapshot = db.query(TaskConfigSnapshot).filter(
        TaskConfigSnapshot.task_id == task_id
    ).first()
    preview = preview_fill_markdown_resume(task, snapshot)
    if not preview.available:
        status_code = 409 if task.status == "running" else 400
        raise HTTPException(status_code=status_code, detail=preview.reason)
    try:
        child = create_fill_markdown_resume_task(db, task, snapshot, preview)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return task_to_response(child, db)


@router.post("/{task_id}/rerun-by-skus", response_model=TaskResponse)
def rerun_by_skus(
    task_id: str,
    request: SkuRerunRequest,
    db: Session = Depends(get_db),
):
    """创建仅针对指定 SKU 重新找图和识图的填写子任务。"""
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    _reject_legacy_task_mapping(task_id)
    snapshot = db.query(TaskConfigSnapshot).filter(
        TaskConfigSnapshot.task_id == task_id
    ).first()
    try:
        preview = preflight_fill_sku_rerun(task, snapshot, request.skus, db=db)
        if not preview.can_create:
            reasons = "；".join(
                f"{item.sku}: {item.reason}" for item in preview.items if not item.can_create
            )
            raise ValueError(f"SKU 预校验未通过：{reasons}")
        from api.config import load_model_defaults, load_parameter_image_defaults
        child = create_fill_sku_rerun_task(
            db,
            task,
            snapshot,
            preview.normalized_skus,
            parameter_image_defaults=load_parameter_image_defaults().model_dump(mode="json"),
            image_model_defaults=load_model_defaults().image_extraction.model_dump(mode="json"),
        )
    except ValueError as error:
        status_code = 409 if task.status == "running" else 400
        raise HTTPException(status_code=status_code, detail=str(error)) from error
    return task_to_response(child, db)


@router.post("/{task_id}/rerun-by-skus/preflight", response_model=SkuRerunPreflightResponse)
def preflight_rerun_by_skus(
    task_id: str,
    request: SkuRerunRequest,
    db: Session = Depends(get_db),
):
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
    try:
        return preflight_fill_sku_rerun(task, snapshot, request.skus, db=db)
    except ValueError as error:
        status_code = 409 if task.status in {"running", "awaiting_review"} else 400
        raise HTTPException(status_code=status_code, detail=str(error)) from error


def _field_image_scan_task(task_id: str, db: Session, *, require_paused: bool = False):
    task = db.query(Task).filter(Task.id == task_id).first()
    snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
    if not task or not snapshot or snapshot.task_type != TaskType.SKU_FIELD_REVIEW.value:
        raise HTTPException(status_code=404, detail="SKU 字段审核任务不存在")
    if require_paused:
        step = db.query(TaskStep).filter(TaskStep.task_id == task_id, TaskStep.step == "image_process").first()
        config = json.loads(snapshot.config_json or "{}")
        pending_manual = task.status == "pending" and bool(config.get("manual_image_skus"))
        paused_manual = task.status == "awaiting_review" and step and step.status == "awaiting_review"
        if not (pending_manual or paused_manual):
            raise HTTPException(status_code=409, detail="任务当前没有等待路径扫描处理")
    return task


def _mapping_review_manual_rerun_task(task_id: str, db: Session) -> Task:
    task = db.query(Task).filter(Task.id == task_id).first()
    snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
    if not task or not snapshot or snapshot.task_type != TaskType.SKU_FIELD_REVIEW.value:
        raise HTTPException(status_code=404, detail="SKU 字段审核任务不存在")
    mapping_step = db.query(TaskStep).filter(
        TaskStep.task_id == task_id, TaskStep.step == "review_mappings",
    ).first()
    if task.status != TaskStatus.AWAITING_REVIEW.value or not mapping_step or mapping_step.status != "awaiting_review":
        raise HTTPException(status_code=409, detail="只有字段映射审核期间可以手动选图重跑 SKU")
    return task


@router.get("/{task_id}/image-scan")
def get_field_image_scan(task_id: str, db: Session = Depends(get_db)):
    from features.parameter_extraction.field_image_scan import load_image_scan
    task = _field_image_scan_task(task_id, db)
    scan = load_image_scan(task)
    snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
    config = json.loads(snapshot.config_json or "{}")
    return _field_image_scan_summary(task, scan, config)


def _field_image_scan_summary(task, scan: dict, config: dict) -> dict:
    from features.review_data.field_task_artifacts import field_task_directory

    contexts = scan.get("contexts") or []
    ignored_skus = list(dict.fromkeys(
        normalize_sku(value) for value in scan.get("ignored_skus") or [] if normalize_sku(value)
    ))
    ignored = set(ignored_skus)
    missing = [str(sku) for sku in scan.get("missing_skus") or [] if normalize_sku(sku) not in ignored]
    missing_set = {normalize_sku(sku) for sku in scan.get("missing_skus") or []}
    image_root = (field_task_directory(task) / "image").resolve()
    processed: list[str] = []
    unavailable = [
        str(sku) for sku in scan.get("unavailable_skus") or []
        if normalize_sku(sku) not in ignored
    ]
    active_contexts = 0
    all_active_processed = True
    for context in contexts:
        sku = normalize_sku(context.get("sku"))
        if sku in ignored:
            continue
        active_contexts += 1
        image = (context.get("image_result") or {}).get("long_image_path")
        path = Path(str(image)).resolve() if image else None
        valid = bool(path and path.is_relative_to(image_root) and path.is_file())
        if valid:
            processed.append(str(context["sku"]))
        else:
            all_active_processed = False
            if sku not in missing_set:
                unavailable.append(str(context["sku"]))
    missing = list(dict.fromkeys(missing))
    unavailable = list(dict.fromkeys(unavailable))
    ready = bool(contexts) and active_contexts > 0 and not missing and not unavailable and all_active_processed
    return {
        "missing_skus": missing,
        "unavailable_skus": unavailable,
        "ignored_skus": ignored_skus,
        "fallback_skus": [str(sku) for sku in scan.get("fallback_skus") or [] if normalize_sku(sku) not in ignored],
        "processed_skus": processed,
        "manual_image_skus": config.get("manual_image_skus") or [],
        "selected_manual_skus": [
            str(context["sku"]) for context in contexts
            if normalize_sku(context.get("sku")) not in ignored
            and str(context.get("record_id")) in (scan.get("manual_selections") or {})
        ],
        "review_required": bool(config.get("image_review_required")),
        "ready_for_review": ready,
    }


@router.post("/{task_id}/image-scan/ignore")
def set_field_image_sku_ignored(task_id: str, request: FieldImageIgnoreRequest, db: Session = Depends(get_db)):
    from features.parameter_extraction.field_image_scan import load_image_scan
    from features.review_data.field_task_artifacts import field_task_directory, image_scan_path, save_image_scan

    task = _field_image_scan_task(task_id, db, require_paused=True)
    scan = load_image_scan(task)
    sku = normalize_sku(request.sku)
    contexts = [item for item in scan.get("contexts") or [] if normalize_sku(item.get("sku")) == sku]
    if len(contexts) != 1:
        raise HTTPException(status_code=400, detail="SKU 不存在或对应多条记录")
    ignored = list(dict.fromkeys(
        normalize_sku(value) for value in scan.get("ignored_skus") or [] if normalize_sku(value)
    ))
    if request.ignored and sku not in ignored:
        summary = _field_image_scan_summary(task, scan, {})
        unresolved = {
            normalize_sku(value)
            for value in [*summary["missing_skus"], *summary["unavailable_skus"]]
        }
        if sku not in unresolved:
            raise HTTPException(status_code=409, detail="只有尚无可用参数图的 SKU 可以忽略")
        ignored.append(sku)
    elif not request.ignored:
        ignored = [value for value in ignored if value != sku]
        image = (contexts[0].get("image_result") or {}).get("long_image_path")
        image_path = Path(str(image)).resolve() if image else None
        image_root = (field_task_directory(task) / "image").resolve()
        valid_image = bool(image_path and image_path.is_relative_to(image_root) and image_path.is_file())
        if not valid_image and not str(contexts[0].get("path") or "").strip():
            scan.setdefault("missing_skus", [])
            if sku not in {normalize_sku(value) for value in scan["missing_skus"]}:
                scan["missing_skus"].append(str(contexts[0].get("sku") or sku))
    scan["ignored_skus"] = ignored
    save_image_scan(image_scan_path(task), scan)
    return {"message": f"SKU {sku}{'已忽略' if request.ignored else '已恢复处理'}"}


@router.get("/{task_id}/image-scan/processed/{sku}")
def get_field_processed_image(task_id: str, sku: str, db: Session = Depends(get_db)):
    """仅从任务自己的图片产物目录提供已拼接的参数图。"""
    from features.parameter_extraction.field_image_scan import load_image_scan
    from features.review_data.field_task_artifacts import field_task_directory
    task = _field_image_scan_task(task_id, db)
    contexts = [item for item in load_image_scan(task).get("contexts") or []
                if str(item.get("sku")) == sku]
    if len(contexts) != 1:
        raise HTTPException(status_code=404, detail="SKU 参数图不存在")
    image = (contexts[0].get("image_result") or {}).get("long_image_path")
    if not image:
        raise HTTPException(status_code=404, detail="SKU 参数图不存在")
    path = Path(str(image)).resolve()
    image_root = (field_task_directory(task) / "image").resolve()
    if not path.is_relative_to(image_root) or not path.is_file():
        raise HTTPException(status_code=404, detail="SKU 参数图不存在")
    return FileResponse(str(path), media_type="image/jpeg")


@router.post("/{task_id}/image-scan/rescan")
def rescan_field_images(
    task_id: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    request: FieldImageRescanRequest | None = None,
):
    task = _field_image_scan_task(task_id, db, require_paused=True)
    from features.parameter_extraction.field_image_scan import load_image_scan
    from features.review_data.field_task_artifacts import image_scan_path, save_image_scan
    scan = load_image_scan(task)
    scan["images_confirmed"] = False
    scan["rescan_mode"] = request.mode if request else "missing"
    save_image_scan(image_scan_path(task), scan)
    task.status = TaskStatus.RUNNING.value
    task.updated_at = datetime.now()
    step = db.query(TaskStep).filter(TaskStep.task_id == task_id, TaskStep.step == "image_process").first()
    step.status = "running"
    step.message = "正在重新扫描路径与参数图" + ("（全部重新拼接）" if scan["rescan_mode"] == "all" else "（仅补扫缺失项）")
    db.commit()
    background_tasks.add_task(execute_task_background, task_id)
    publish_event(task_id, {"event": "task_resumed", "data": {"message": step.message}})
    return {"message": step.message}


@router.post("/{task_id}/image-scan/confirm")
def confirm_field_images(task_id: str, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """人工确认全部拼接图后才启动参数提取。"""
    from features.parameter_extraction.field_image_scan import load_image_scan
    from features.review_data.field_task_artifacts import image_scan_path, save_image_scan
    task = _field_image_scan_task(task_id, db, require_paused=True)
    snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
    step = db.query(TaskStep).filter(TaskStep.task_id == task_id, TaskStep.step == "image_process").first()
    if task.status != TaskStatus.AWAITING_REVIEW.value or not step or step.status != "awaiting_review":
        raise HTTPException(status_code=409, detail="当前任务不在参数图确认阶段")
    scan = load_image_scan(task)
    if not _field_image_scan_summary(task, scan, json.loads(snapshot.config_json or "{}")).get("ready_for_review"):
        raise HTTPException(status_code=409, detail="仍有参数图未拼接完成，请先补图或重新扫描")
    scan["images_confirmed"] = True
    save_image_scan(image_scan_path(task), scan)
    task.status = TaskStatus.RUNNING.value
    task.updated_at = datetime.now()
    step = db.query(TaskStep).filter(TaskStep.task_id == task_id, TaskStep.step == "image_process").first()
    step.status = "running"
    step.message = "拼接图已确认，开始提取参数"
    db.commit()
    background_tasks.add_task(execute_task_background, task_id)
    publish_event(task_id, {"event": "task_resumed", "data": {"message": step.message}})
    return {"message": step.message}


@router.post("/{task_id}/image-scan/manual/preflight", response_model=ManualSkuRerunPreflightResponse)
def preview_field_manual_images(task_id: str, request: ManualSkuRerunRequest, db: Session = Depends(get_db)):
    from features.parameter_extraction.field_image_scan import manual_image_preview, prepare_pending_manual_images
    task = _field_image_scan_task(task_id, db, require_paused=True)
    try:
        if task.status == "pending":
            snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
            skus = json.loads(snapshot.config_json or "{}").get("manual_image_skus") or []
            if normalize_sku(request.sku) not in skus:
                raise ValueError("SKU 不在启动前人工选图列表中")
            prepare_pending_manual_images(task, snapshot)
        return manual_image_preview(task, request.sku)[0]
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.get("/{task_id}/image-scan/manual/images/{sku}/{image_id}")
def get_field_manual_image(task_id: str, sku: str, image_id: str, db: Session = Depends(get_db)):
    from features.parameter_extraction.field_image_scan import manual_image_preview
    task = _field_image_scan_task(task_id, db, require_paused=True)
    try:
        _, images = manual_image_preview(task, sku)
        if image_id not in images:
            raise ValueError("图片已失效或不属于当前 SKU")
        return FileResponse(str(images[image_id]))
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.post("/{task_id}/image-scan/manual")
def save_field_manual_images(task_id: str, request: ManualSkuRerunRequest, db: Session = Depends(get_db)):
    from features.parameter_extraction.field_image_scan import save_manual_images, stitch_manual_images
    task = _field_image_scan_task(task_id, db, require_paused=True)
    try:
        if task.status == "pending":
            snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
            if normalize_sku(request.sku) not in (json.loads(snapshot.config_json or "{}").get("manual_image_skus") or []):
                raise ValueError("SKU 不在启动前人工选图列表中")
        preview = save_manual_images(task, request.sku, request.image_ids)
        stitch_manual_images(task, preview.record_id)
        return {"message": "已拼接手动选择的参数图"}
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.post("/{task_id}/mapping-review/manual-rerun/preflight", response_model=ManualSkuRerunPreflightResponse)
def preview_mapping_review_manual_rerun_images(
    task_id: str, request: ManualSkuRerunRequest, db: Session = Depends(get_db),
):
    from features.parameter_extraction.field_image_scan import manual_image_preview
    task = _mapping_review_manual_rerun_task(task_id, db)
    try:
        return manual_image_preview(task, request.sku)[0]
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.get("/{task_id}/mapping-review/manual-rerun/images/{sku}/{image_id}")
def get_mapping_review_manual_rerun_image(
    task_id: str, sku: str, image_id: str, db: Session = Depends(get_db),
):
    from features.parameter_extraction.field_image_scan import manual_image_preview
    task = _mapping_review_manual_rerun_task(task_id, db)
    try:
        _, images = manual_image_preview(task, sku)
        image_path = images.get(image_id)
        if not image_path:
            raise ValueError("图片已失效或不属于当前 SKU")
        return FileResponse(str(image_path))
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.post("/{task_id}/mapping-review/manual-rerun")
def rerun_mapping_review_sku_with_manual_images(
    task_id: str,
    request: ManualSkuRerunRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """在映射审核中替换一个 SKU 的参数图并重建审核草稿。"""
    from features.parameter_extraction.field_image_scan import prepare_mapping_review_sku_rerun
    task = _mapping_review_manual_rerun_task(task_id, db)
    try:
        preview = prepare_mapping_review_sku_rerun(task, request.sku, request.image_ids)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    for step in db.query(TaskStep).filter(TaskStep.task_id == task_id):
        if step.step in {"image_process", "extract", "review_mappings"}:
            step.status, step.progress, step.error = "running", 0, None
    task.status = TaskStatus.RUNNING.value
    task.updated_at = datetime.now()
    db.commit()
    message = f"正在使用手动选择的 {len(request.image_ids)} 张图片重跑 SKU {preview.sku}"
    background_tasks.add_task(execute_task_background, task_id)
    publish_event(task_id, {"event": "task_resumed", "data": {"message": message}})
    return {"message": message, "sku": preview.sku}


@router.post("/{task_id}/manual-rerun/preflight", response_model=ManualSkuRerunPreflightResponse)
def preflight_manual_sku_rerun(
    task_id: str,
    request: ManualSkuRerunRequest,
    db: Session = Depends(get_db),
):
    """校验单个 SKU，并返回可供人工选择的全部详情图。"""
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
    try:
        return preflight_fill_manual_sku_rerun_service(task, snapshot, request.sku, db=db,
                **({"record_id": request.record_id} if request.record_id else {}))
    except ValueError as error:
        status_code = 409 if task.status in {"running", "awaiting_review"} else 400
        raise HTTPException(status_code=status_code, detail=str(error)) from error


@router.get("/{task_id}/manual-rerun/images/{sku}/{image_id}")
def get_manual_sku_rerun_image(
    task_id: str,
    sku: str,
    image_id: str,
    db: Session = Depends(get_db),
    record_id: str = "",
):
    """按当前 SKU 详情目录重新校验后读取手动选图预览，不接受本地路径。"""
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
    try:
        _, selected = resolve_manual_sku_rerun_images(
            task,
            snapshot,
            sku,
            [image_id],
            db=db,
            **({"record_id": record_id} if record_id else {}),
        )
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    image_path = selected[0]
    media_types = {
        ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
    }
    return FileResponse(path=str(image_path), media_type=media_types[image_path.suffix.lower()])


@router.post("/{task_id}/manual-rerun", response_model=TaskResponse)
def create_manual_sku_rerun(
    task_id: str,
    request: ManualSkuRerunRequest,
    db: Session = Depends(get_db),
):
    """创建使用人工选图拼接的单 SKU 填写参数重跑子任务。"""
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    _reject_legacy_task_mapping(task_id)
    snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
    try:
        preview, selected = resolve_manual_sku_rerun_images(
            task,
            snapshot,
            request.sku,
            request.image_ids,
            db=db,
            **({"record_id": request.record_id} if request.record_id else {}),
        )
        from api.config import load_model_defaults, load_parameter_image_defaults
        child = create_fill_sku_rerun_task(
            db,
            task,
            snapshot,
            [preview.sku],
            parameter_image_defaults=load_parameter_image_defaults().model_dump(mode="json"),
            image_model_defaults=load_model_defaults().image_extraction.model_dump(mode="json"),
            manual_image_selection={
                "sku": preview.sku,
                "image_paths": [str(path) for path in selected],
                "image_count": len(selected),
            },
            **({"record_ids": [request.record_id]} if request.record_id else {}),
        )
    except ValueError as error:
        status_code = 409 if task.status in {"running", "awaiting_review"} else 400
        raise HTTPException(status_code=status_code, detail=str(error)) from error
    return task_to_response(child, db)


@router.post("/{task_id}/manual-rerun/previews")
def prepare_manual_previews(task_id: str, request: ManualBatchRerunRequest, db: Session = Depends(get_db)):
    from features.workflow.manual_preview_cache import prepare_previews
    task = db.get(Task, task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    snapshot = db.query(TaskConfigSnapshot).filter_by(task_id=task_id).first()
    try:
        return {"items": prepare_previews(task, snapshot, request.selections, db=db)}
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.get("/{task_id}/manual-rerun/previews/{token}/{image_id}")
def get_cached_manual_preview(task_id: str, token: str, image_id: str, original: bool = False,
                              db: Session = Depends(get_db)):
    from features.workflow.manual_preview_cache import cached_image
    if not db.get(Task, task_id):
        raise HTTPException(404, "任务不存在")
    try:
        path = cached_image(task_id, token, image_id, original=original)
    except ValueError as error:
        raise HTTPException(404, str(error)) from error
    return FileResponse(str(path), headers={"Cache-Control": "private, no-cache"})


@router.post("/{task_id}/manual-rerun/batch", response_model=TaskResponse)
def create_manual_batch_rerun(task_id: str, request: ManualBatchRerunRequest, db: Session = Depends(get_db)):
    """全部记录选齐后，沿用填写重跑流程创建一个待执行任务。"""
    task = db.get(Task, task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    _reject_legacy_task_mapping(task_id)
    snapshot = db.query(TaskConfigSnapshot).filter_by(task_id=task_id).first()
    try:
        preview, selections = resolve_manual_batch_images(task, snapshot, request.selections, db=db)
        from api.config import load_model_defaults, load_parameter_image_defaults
        child = create_fill_sku_rerun_task(db, task, snapshot, preview.normalized_skus,
            record_ids=list(selections), manual_image_selection={"records": selections,
                "image_count": sum(len(item["image_paths"]) for item in selections.values())},
            parameter_image_defaults=load_parameter_image_defaults().model_dump(mode="json"),
            image_model_defaults=load_model_defaults().image_extraction.model_dump(mode="json"))
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    return task_to_response(child, db)


@router.post("/{task_id}/retry")
def retry_task(task_id: str, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """从持久化检查点继续失败任务，不重复执行已完成的步骤。"""
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    _reject_legacy_task_mapping(task_id)
    if task.status != "failed":
        raise HTTPException(
            status_code=409,
            detail=f"只有失败任务可以重新发送，当前状态: {task.status}",
        )

    task.status = "running"
    task.completed_at = None
    task.updated_at = datetime.now()
    db.query(TaskStep).filter(
        TaskStep.task_id == task_id,
        TaskStep.status == "failed",
    ).update({
        TaskStep.status: "pending",
        TaskStep.progress: 0,
        TaskStep.message: "准备从失败位置继续",
        TaskStep.error: None,
    })
    db.commit()

    snapshot = db.query(TaskConfigSnapshot).filter(
        TaskConfigSnapshot.task_id == task_id
    ).first()
    task_type = snapshot.task_type if snapshot else TaskType.EXTRACT_REVIEW.value
    config_data = json.loads(snapshot.config_json or "{}") if snapshot else {}
    legacy_fill = (
        task_type == TaskType.FILL_PARAMETERS.value
        and int(config_data.get("field_workflow_version", 0)) < 1
    )
    if legacy_fill:
        existing_steps = {
            step.step
            for step in db.query(TaskStep).filter(TaskStep.task_id == task_id).all()
        }
        if "review_mappings" not in existing_steps:
            db.add(TaskStep(
                task_id=task_id,
                step="review_mappings",
                status="pending",
                progress=0,
                message="准备审核字段映射",
            ))
        if "prepare_fields" not in existing_steps:
            db.add(TaskStep(
                task_id=task_id,
                step="prepare_fields",
                status="pending",
                progress=0,
                message="准备飞书字段",
            ))
        if "fill_empty_values" not in existing_steps:
            db.add(
                TaskStep(
                    task_id=task_id,
                    step="fill_empty_values",
                    status="pending",
                    progress=0,
                    message="准备补全空白字段",
                )
            )
        db.commit()
        background_tasks.add_task(execute_fill_task_background, task_id)
        message = "任务已重新发送"
    else:
        background_tasks.add_task(execute_task_background, task_id)
        message = (
            "任务已重新发送，将复用已保存的阶段产物"
            if int(config_data.get("field_workflow_version", 0)) >= 1
            else "任务已重新发送，将跳过已成功的图片和步骤"
        )

    publish_event(task_id, {
        "event": "task_retrying",
        "data": {"message": message},
    })
    return {"message": message, "task_id": task_id}


@router.post("/{task_id}/cancel")
def cancel_task(task_id: str, db: Session = Depends(get_db)):
    """请求取消正在执行的任务。执行器会在当前阶段结束后安全停止。"""
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")

    if task.status == "cancelled":
        return {"message": "任务已取消", "task_id": task_id}
    if task.status != "running":
        raise HTTPException(status_code=409, detail="只有执行中的任务可以取消")

    task.status = "cancelled"
    task.updated_at = datetime.now()

    running_step = db.query(TaskStep).filter(
        TaskStep.task_id == task_id,
        TaskStep.status == "running",
    ).first()
    if running_step:
        running_step.status = "cancelled"
        running_step.message = "任务已取消"
        running_step.error = None

    db.commit()
    publish_event(task_id, {
        "event": "task_cancelled",
        "data": {"message": "任务已取消"},
    })
    return {"message": "已提交取消请求", "task_id": task_id}


@router.get("/{task_id}/result")
def get_task_result(task_id: str, db: Session = Depends(get_db)):
    """获取任务结果"""
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    
    _, result = _load_task_result(task)
    public_result = dict(result)
    public_result.pop("stage_one_markdown_artifact", None)
    public_result.pop("stage_two_markdown_artifact", None)
    public_result.pop("traceability_artifact", None)
    public_result.pop("merged_markdown_artifact", None)
    fill_import_artifact = public_result.pop("fill_import_artifact", None)
    public_result.pop("sku_review_artifact", None)
    public_result.pop("additional_review_artifact", None)
    public_result.pop("source_import_artifact", None)
    public_result.pop("order_review_artifact", None)
    public_result["fill_import_available"] = bool(
        fill_import_artifact and Path(str(fill_import_artifact)).is_file()
    )
    public_result["stage_one_markdown_available"] = bool(
        result.get("stage_one_markdown_artifact")
        and Path(result["stage_one_markdown_artifact"]).is_file()
    )
    public_result["stage_two_markdown_available"] = bool(
        result.get("stage_two_markdown_artifact")
        and Path(result["stage_two_markdown_artifact"]).is_file()
    )
    public_result["traceability_artifact_available"] = bool(
        result.get("traceability_artifact")
        and Path(result["traceability_artifact"]).is_file()
    )
    public_result["merged_markdown_available"] = bool(
        result.get("merged_markdown_artifact")
        and Path(result["merged_markdown_artifact"]).is_file()
    )
    public_result["images"] = [
        _public_image(image)
        for image in result.get("images", [])
        if isinstance(image, dict)
    ]
    return public_result


@router.get("/{task_id}/images/{image_id}")
def get_task_image(
    task_id: str,
    image_id: str,
    download: bool = Query(default=False),
    db: Session = Depends(get_db),
):
    """按任务结果中的图片 ID 安全读取图片，不接受本地路径。"""
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")

    _, result = _load_task_result(task)
    image = next(
        (
            item
            for item in result.get("images", [])
            if isinstance(item, dict) and item.get("id") == image_id
        ),
        None,
    )
    if not image or not image.get("source_path"):
        raise HTTPException(status_code=404, detail="图片不存在")

    image_path = Path(image["source_path"])
    if not image_path.is_file():
        raise HTTPException(status_code=404, detail="图片文件不存在")

    media_types = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".gif": "image/gif",
        ".bmp": "image/bmp",
    }
    media_type = media_types.get(image_path.suffix.lower())
    if not media_type:
        raise HTTPException(status_code=415, detail="不支持的图片格式")

    return FileResponse(
        path=str(image_path),
        media_type=media_type,
        filename=image.get("filename") or image_path.name if download else None,
        content_disposition_type="attachment" if download else "inline",
    )


@router.get("/{task_id}/fill-log")
def download_fill_log(task_id: str, db: Session = Depends(get_db)):
    """下载填写参数任务的 Excel 审计日志。"""
    from fastapi.responses import FileResponse

    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    snapshot = db.query(TaskConfigSnapshot).filter(
        TaskConfigSnapshot.task_id == task_id
    ).first()
    if not snapshot or not snapshot.log_file:
        raise HTTPException(status_code=404, detail="填写参数日志不存在")
    log_path = Path(snapshot.log_file)
    if not log_path.exists():
        raise HTTPException(status_code=404, detail="填写参数日志文件不存在")
    return FileResponse(
        path=str(log_path),
        filename=f"{task.name}_填写参数日志.xlsx",
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@router.get("/{task_id}/review-excel")
def download_review_excel(task_id: str, db: Session = Depends(get_db)):
    """下载单个审核表或包含多份审核表的 ZIP。"""
    from fastapi.responses import FileResponse
    
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    
    if not task.review_file:
        raise HTTPException(status_code=404, detail="审核表不存在")
    
    review_path = Path(task.review_file)
    task_review_dir = settings.EXPORTS_DIR / task_id
    archives = sorted(task_review_dir.glob("*.zip"))
    if archives:
        review_path = archives[0]
    if not review_path.is_file():
        raise HTTPException(status_code=404, detail="审核表文件不存在")
    
    filename = review_path.name
    media_type = (
        "application/zip"
        if review_path.suffix.lower() == ".zip"
        else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    return FileResponse(
        path=str(review_path),
        filename=filename,
        media_type=media_type,
    )


@router.get("/{task_id}/fill-import-excel")
def download_fill_import_excel(task_id: str, db: Session = Depends(get_db)):
    """下载 SKU/新增参数审核产生的方便填写参数宽表。"""
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    _, result = _load_task_result(task)
    artifact = Path(str(result.get("fill_import_artifact") or ""))
    if not artifact.is_file():
        raise HTTPException(status_code=404, detail="方便填写参数导入数据不存在")
    return FileResponse(
        path=str(artifact),
        filename=artifact.name,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


def _download_stage_markdown(task: Task, stage: str) -> FileResponse:
    _, result = _load_task_result(task)
    key = "stage_one_markdown_artifact" if stage == "stage-one" else "stage_two_markdown_artifact"
    artifact_value = result.get(key)
    if not artifact_value:
        raise HTTPException(status_code=404, detail="该阶段 Markdown 产物不存在")
    artifact_path = Path(str(artifact_value))
    if not artifact_path.is_file():
        raise HTTPException(status_code=404, detail="该阶段 Markdown 文件不存在")
    from features.field_review.reviewed_markdown import reviewed_markdown_artifact
    artifact_path = reviewed_markdown_artifact(task.id, artifact_path)
    return FileResponse(
        path=str(artifact_path),
        filename=artifact_path.name,
        media_type="application/zip" if artifact_path.suffix.lower() == ".zip" else "text/markdown; charset=utf-8",
    )


@router.get("/{task_id}/traceability-excel")
def download_traceability_excel(task_id: str, db: Session = Depends(get_db)):
    """下载 original_id 溯源生成的字段对比表。"""
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    _, result = _load_task_result(task)
    artifact_value = result.get("traceability_artifact")
    artifact_path = Path(str(artifact_value)) if artifact_value else None
    if not artifact_path or not artifact_path.is_file():
        raise HTTPException(status_code=404, detail="字段对比表不存在")
    return FileResponse(
        path=str(artifact_path),
        filename="字段对比表.xlsx",
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@router.get("/{task_id}/stage-one-markdown")
def download_stage_one_markdown(task_id: str, db: Session = Depends(get_db)):
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    return _download_stage_markdown(task, "stage-one")


@router.get("/{task_id}/stage-two-markdown")
def download_stage_two_markdown(task_id: str, db: Session = Depends(get_db)):
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    return _download_stage_markdown(task, "stage-two")


@router.get("/{task_id}/merged-markdown")
def download_merged_markdown(task_id: str, db: Session = Depends(get_db)):
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    _, result = _load_task_result(task)
    artifact_value = result.get("merged_markdown_artifact")
    artifact_path = Path(str(artifact_value)) if artifact_value else None
    if not artifact_path or not artifact_path.is_file():
        raise HTTPException(status_code=404, detail="统一参数合并 Markdown 不存在")
    from features.field_review.reviewed_markdown import reviewed_markdown_artifact
    artifact_path = reviewed_markdown_artifact(task_id, artifact_path)
    return FileResponse(
        path=str(artifact_path),
        filename=artifact_path.name,
        media_type="application/zip" if artifact_path.suffix.lower() == ".zip" else "text/markdown; charset=utf-8",
    )


def _mapping_review_page_payload(payload: dict) -> dict:
    # 原始参数仍保存在任务检查点，审核页只需要品类名称。
    return {**payload, "contexts": [
        {key: context.get(key) for key in ("category", "table_name", "major_category", "minor_category")}
        for context in payload.get("contexts") or []
    ]}


@router.get("/{task_id}/mapping-review")
def get_mapping_review_v5(task_id: str, db: Session = Depends(get_db)):
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    try:
        review = load_mapping_review(task_id)
        if review.get("status") == "pending" and (review.get("draft") or {}).get("apply_group_rules"):
            from features.field_review.category_group_rules import group_baseline
            if review.get("group_baseline") != group_baseline(db):
                review = rebase_mapping_review(db, task_id, force_recalculate=True)
        if (task.status == TaskStatus.AWAITING_REVIEW.value
                and review.get("status") == "pending" and not review.get("major_rule_hits_included")
                and any(str(item.get("group_id") or "").startswith("major:") for item in review.get("decisions") or [])):
            review = rebase_mapping_review(db, task_id, force_recalculate=True)
        return _mapping_review_page_payload(review)
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.post("/{task_id}/mapping-review/ai-sort-paths")
def sort_mapping_review_v5_paths(task_id: str, payload: dict = Body(...), db: Session = Depends(get_db)):
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
    if not snapshot or snapshot.task_type != TaskType.SKU_FIELD_REVIEW.value:
        raise HTTPException(status_code=400, detail="只有 SKU 字段审核任务支持 AI 原路径排序")
    if task.status != TaskStatus.AWAITING_REVIEW.value:
        raise HTTPException(status_code=409, detail="只有待审核任务可以重新排列原路径")
    version = payload.get("expected_base_version")
    if type(version) is not int:
        raise HTTPException(status_code=422, detail="expected_base_version 必须是整数")
    try:
        return _mapping_review_page_payload(sort_mapping_review_paths(task_id, expected_base_version=version))
    except CodexRecommendationError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.get("/{task_id}/mapping-review/ai-context")
def get_mapping_review_ai_context(task_id: str, db: Session = Depends(get_db)):
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    try:
        review = load_mapping_review(task_id)
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    draft = review.get("draft") or {}
    draft_hash = hashlib.sha256(json.dumps(
        draft, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    return {
        "task_id": task_id, "task_status": task.status,
        "review_status": review.get("status"), "phase": review.get("phase"),
        "base_version": review.get("base_version"), "draft_sha256": draft_hash,
        "draft_summary": {
            "assignment_count": len(draft.get("assignments") or {}),
            "priority_count": len(draft.get("priorities") or {}),
        },
        "new_paths": [{
            key: item.get(key) for key in (
                "source_path", "assignment_key", "category_scope",
                "available_category_scopes", "current_target_path", "current_action",
                "existing_category_rule_id", "occurrences",
            )
        } for item in review.get("new_paths") or []],
        "contexts": [{
            key: context.get(key) for key in (
                "category", "table_name", "major_category", "minor_category",
            )
        } for context in review.get("contexts") or []],
    }


@router.get("/{task_id}/mapping-review/ai-recommendations")
def get_mapping_review_ai_recommendations(task_id: str, db: Session = Depends(get_db)):
    if not db.query(Task).filter(Task.id == task_id).first():
        raise HTTPException(status_code=404, detail="任务不存在")
    try:
        return get_task_recommendations(db, task_id)
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.post("/{task_id}/mapping-review/ai-recommendations/generate")
def generate_mapping_review_ai_recommendations(task_id: str, db: Session = Depends(get_db)):
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.status != TaskStatus.AWAITING_REVIEW.value:
        raise HTTPException(status_code=409, detail="只有待审核任务可以生成映射建议")
    try:
        return generate_task_recommendations(db, task_id)
    except RecommendationConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except CodexRecommendationError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except Exception as error:
        raise HTTPException(status_code=502, detail="Codex 生成建议失败，可稍后重试") from error


@router.post("/{task_id}/mapping-review/ai-recommendations/apply")
def apply_mapping_review_ai_recommendations(
    task_id: str, payload: dict = Body(...), db: Session = Depends(get_db),
):
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.status != TaskStatus.AWAITING_REVIEW.value:
        raise HTTPException(status_code=409, detail="只有待审核任务可以套用映射建议")
    try:
        selected = payload.get("selected_assignment_keys")
        if not isinstance(selected, list) or any(not isinstance(key, str) for key in selected):
            raise ValueError("所选建议格式无效")
        saved, sheet = apply_task_recommendations(
            db, task_id,
            recommendation_id=str(payload.get("recommendation_id") or ""),
            selected_assignment_keys=selected,
            expected_base_version=int(payload.get("expected_base_version")),
            expected_draft_sha256=str(payload.get("expected_draft_sha256") or ""),
        )
        return {"review": _mapping_review_page_payload(saved), "recommendations": sheet}
    except RecommendationConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.put("/{task_id}/mapping-review/draft")
def update_mapping_review_v5_draft(
    task_id: str,
    draft: dict = Body(...),
    db: Session = Depends(get_db),
):
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.status != TaskStatus.AWAITING_REVIEW.value:
        raise HTTPException(status_code=409, detail="只有待审核任务可以修改映射草稿")
    try:
        return _mapping_review_page_payload(save_mapping_review_draft(task_id, draft, db=db))
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.post("/{task_id}/mapping-review/recalculate")
def recalculate_mapping_review_v5(
    task_id: str,
    draft: dict = Body(...),
    db: Session = Depends(get_db),
):
    if not db.query(Task).filter(Task.id == task_id).first():
        raise HTTPException(status_code=404, detail="任务不存在")
    try:
        return recalculate_mapping_review(db, task_id=task_id, draft=draft)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.post("/{task_id}/mapping-review/open-path")
def open_mapping_review_path(task_id: str, payload: dict = Body(...), db: Session = Depends(get_db)):
    if not db.query(Task).filter(Task.id == task_id).first():
        raise HTTPException(status_code=404, detail="任务不存在")
    try:
        return open_mapping_review_occurrence(
            task_id,
            source_path=str(payload.get("source_path") or ""),
            occurrence_index=int(payload.get("occurrence_index") or 0),
            reveal=bool(payload.get("reveal")),
        )
    except (TypeError, ValueError) as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.post("/{task_id}/mapping-review/rebase")
def rebase_mapping_review_v5(
    task_id: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    reset_path_decisions: bool = False,
):
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.status != TaskStatus.AWAITING_REVIEW.value:
        raise HTTPException(status_code=409, detail="只有待审核任务可以重新基线化")
    try:
        result = rebase_mapping_review(db, task_id, reset_path_decisions=reset_path_decisions)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    if result.get("status") == "completed":
        _resume_task_after_mapping_review(
            task,
            background_tasks,
            db,
            message="标准映射已覆盖全部字段，任务自动继续",
        )
        return {**_mapping_review_page_payload(result), "task_resumed": True}
    return _mapping_review_page_payload(result)


@router.post("/{task_id}/mapping-review/feishu-field-suggestions")
def get_feishu_field_suggestions(task_id: str, request: MappingReviewFocusedSuggestionRequest, db: Session = Depends(get_db)):
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.status != TaskStatus.AWAITING_REVIEW.value:
        raise HTTPException(status_code=409, detail="只有待审核任务可以计算映射建议")
    try:
        return focused_feishu_field_suggestions(task_id, request.draft.model_dump(mode="json"), request.source_path)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.post(
    "/{task_id}/mapping-review/suggestions",
    response_model=MappingReviewFocusedSuggestionResponse,
)
def get_focused_mapping_review_suggestions(
    task_id: str,
    request: MappingReviewFocusedSuggestionRequest,
    db: Session = Depends(get_db),
):
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.status != TaskStatus.AWAITING_REVIEW.value:
        raise HTTPException(status_code=409, detail="只有待审核任务可以计算映射建议")
    try:
        return focused_mapping_review_suggestions(
            db,
            task_id=task_id,
            draft=request.draft.model_dump(mode="json"),
            source_path=request.source_path,
            search=request.search,
            limit=request.limit,
            stage=request.stage,
            category_group_id=request.category_group_id,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.post(
    "/{task_id}/mapping-review/pre-replace-preview",
    response_model=MappingReviewPreReplaceResponse,
)
def preview_mapping_review_pre_replace(
    task_id: str,
    request: MappingReviewPreReplaceRequest,
    db: Session = Depends(get_db),
):
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.status != TaskStatus.AWAITING_REVIEW.value:
        raise HTTPException(status_code=409, detail="只有待审核任务可以预览替换")
    try:
        return preview_pre_replace(
            db,
            task_id=task_id,
            draft=request.draft.model_dump(mode="json"),
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.post("/{task_id}/mapping-review/collisions")
def preview_mapping_review_collisions(task_id: str, draft: dict = Body(...), db: Session = Depends(get_db)):
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    try:
        return preview_mapping_collisions(db, task_id=task_id, draft=draft)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.post("/{task_id}/mapping-review/complete")
def complete_mapping_review_v5(
    task_id: str,
    background_tasks: BackgroundTasks,
    payload: dict = Body(...),
    db: Session = Depends(get_db),
):
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.status != TaskStatus.AWAITING_REVIEW.value:
        raise HTTPException(status_code=409, detail="只有待审核任务可以完成映射审核")
    try:
        review = load_mapping_review(task_id)
        if review.get("status") == "completed":
            if int(review.get("base_version") or 0) != int(payload.get("expected_version") or 0):
                raise ValueError("草稿基准版本与提交版本不一致，请先重新基线化")
            result = {
                "version": int(review.get("committed_version") or review.get("base_version") or 0),
                "phase": review.get("phase"),
                "already_completed": True,
            }
        else:
            result = complete_mapping_review(
                db,
                task_id=task_id,
                expected_version=int(payload.get("expected_version") or 0),
            )
    except MappingVersionConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        status_code = 409 if "版本" in str(error) else 400
        raise HTTPException(status_code=status_code, detail=str(error)) from error
    _resume_task_after_mapping_review(
        task,
        background_tasks,
        db,
        message="V5 映射审核通过",
    )
    return {"message": "映射审核通过，任务已继续", **result}


@router.post("/{task_id}/mapping-review/reopen-after-failure")
def reopen_mapping_review_after_failure(task_id: str, db: Session = Depends(get_db)):
    """让映射已完成、后续失败的 SKU/填写任务回到可编辑的映射审核。"""
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.status != TaskStatus.FAILED.value:
        raise HTTPException(status_code=409, detail="只有失败任务可以返回映射审核")
    snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
    if not snapshot or snapshot.task_type not in {
        TaskType.SKU_FIELD_REVIEW.value,
        TaskType.FILL_PARAMETERS.value,
    }:
        raise HTTPException(status_code=400, detail="当前任务不支持返回映射审核")
    failed_steps = {
        step.step for step in db.query(TaskStep).filter(
            TaskStep.task_id == task_id,
            TaskStep.status == "failed",
        )
    }
    if snapshot.task_type == TaskType.FILL_PARAMETERS.value and "prepare_fields" not in failed_steps:
        raise HTTPException(status_code=409, detail="只有准备飞书字段失败的填写任务可以返回映射审核")
    if snapshot.task_type == TaskType.SKU_FIELD_REVIEW.value:
        from features.workflow.field_workflow_executor import order_review_path
        if order_review_path(task_id).exists():
            raise HTTPException(status_code=409, detail="字段排序审核已生成，请使用字段排序回退入口")
    try:
        review = reopen_mapping_review(db, task_id)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error

    for step in db.query(TaskStep).filter(TaskStep.task_id == task_id):
        if step.step == "review_mappings":
            step.status, step.progress, step.message, step.error = "awaiting_review", 0, "请重新确认字段映射与字段处理方案", None
        elif step.status == "failed":
            step.status, step.progress, step.error = "pending", 0, None
    task.status = TaskStatus.AWAITING_REVIEW.value
    task.completed_at = None
    task.updated_at = datetime.now()
    db.commit()
    publish_event(task_id, {"event": "task_awaiting_review", "data": {"message": "已返回字段映射审核"}})
    return {"message": "已返回字段映射审核", "base_version": review.get("base_version")}


@router.get("/{task_id}/value-review")
def get_fill_value_review(
    task_id: str,
    sku: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    if not db.query(Task).filter(Task.id == task_id).first():
        raise HTTPException(status_code=404, detail="任务不存在")
    try:
        return value_review_response(load_value_review(task_id), sku=sku)
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.put("/{task_id}/value-review/draft")
def update_fill_value_review(
    task_id: str,
    request: ValueReviewDraftUpdate,
    db: Session = Depends(get_db),
):
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.status != TaskStatus.AWAITING_REVIEW.value:
        raise HTTPException(status_code=409, detail="只有待审核任务可以修改参数值草稿")
    try:
        payload = save_value_review(
            task_id, request.expected_revision, request.actions,
            bulk_action=request.bulk_action, bulk_sku=request.bulk_sku,
        )
        return value_review_response(payload, sku=request.bulk_sku)
    except ValueReviewRevisionConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.post("/{task_id}/value-review/complete")
def complete_fill_value_review(
    task_id: str,
    request: ValueReviewCompleteRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.status != TaskStatus.AWAITING_REVIEW.value:
        raise HTTPException(status_code=409, detail="只有待审核任务可以确认参数值审核")
    try:
        payload = complete_value_review(task_id, request.expected_revision)
    except ValueReviewRevisionConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    task.status = TaskStatus.RUNNING.value
    task.updated_at = datetime.now()
    db.commit()
    background_tasks.add_task(execute_fill_task_background, task_id)
    publish_event(task_id, {"event": "task_resumed", "data": {"message": "参数值审核通过"}})
    return {"message": "参数值审核已确认，任务继续写入", **value_review_response(payload)}


@router.get("/{task_id}/order-review")
def get_field_order_review(task_id: str, db: Session = Depends(get_db)):
    from features.field_review.field_ordering_service import load_order_review
    from features.workflow.field_workflow_executor import order_review_path

    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    try:
        from features.workflow.field_workflow_executor import order_scope_metadata
        review = load_order_review(order_review_path(task_id))
        if review.get("status") != "completed":
            review.update(order_scope_metadata(db, task_id))
        return review
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.post("/{task_id}/order-review/remap")
def remap_field_order_review(task_id: str, db: Session = Depends(get_db)):
    from features.field_review.field_ordering_service import load_order_review
    from features.workflow.field_workflow_executor import order_review_path, rebuild_order_review_from_mapping

    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
    if not snapshot or snapshot.task_type != TaskType.SKU_FIELD_REVIEW.value:
        raise HTTPException(status_code=400, detail="只有 SKU 字段审核任务支持重新映射排序")
    if task.status != TaskStatus.AWAITING_REVIEW.value:
        raise HTTPException(status_code=409, detail="只有待审核任务可以重新映射")
    try:
        path = order_review_path(task_id)
        if load_order_review(path).get("status") != "pending":
            raise ValueError("字段排序审核当前不是待审核状态")
        return rebuild_order_review_from_mapping(db, task_id, refresh_mapping=True)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post("/{task_id}/order-review/complete")
def complete_field_order_review(
    task_id: str,
    background_tasks: BackgroundTasks,
    payload: dict = Body(...),
    db: Session = Depends(get_db),
):
    from features.field_review.field_ordering_service import complete_order_review, load_order_review, save_order_review
    from features.workflow.field_workflow_executor import order_review_path
    from features.field_review.global_field_order_service import (
        GlobalFieldOrderDraftConflict,
        GlobalFieldOrderVersionConflict,
        global_field_order_draft,
        replace_global_field_order,
    )

    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
    if not snapshot or snapshot.task_type != TaskType.SKU_FIELD_REVIEW.value:
        raise HTTPException(status_code=400, detail="只有 SKU 字段审核任务支持字段排序审核")
    final_paths = payload.get("final_paths")
    if not isinstance(final_paths, list) or not all(isinstance(item, str) for item in final_paths):
        raise HTTPException(status_code=422, detail="final_paths 必须是字段路径数组")
    path = order_review_path(task_id)
    if task.status != TaskStatus.AWAITING_REVIEW.value:
        # 排序确认请求与后台生成产物并发完成时，重复提交应安全地返回最终状态。
        try:
            existing = load_order_review(path)
        except ValueError:
            existing = {}
        if task.status == TaskStatus.COMPLETED.value and existing.get("status") == "completed":
            return {
                "message": "字段排序已确认，任务已完成",
                "field_count": len(existing.get("final_paths") or []),
                "task_status": TaskStatus.COMPLETED.value,
                "already_completed": True,
            }
        raise HTTPException(status_code=409, detail=f"任务当前状态为 {task.status}，无法提交字段顺序")
    try:
        existing = load_order_review(path)
        expected_order_version = int(payload["global_order_version"])
        expected_mapping_version = int(payload["global_mapping_version"])
        expected_draft_revision = int(payload["global_draft_revision"])
    except (KeyError, TypeError, ValueError) as error:
        raise HTTPException(status_code=422, detail="缺少全局排序版本信息") from error
    if (
        expected_order_version != int(existing.get("global_order_version") or 0)
        or expected_mapping_version != int(existing.get("global_mapping_version") or 0)
        or expected_draft_revision != int(existing.get("global_draft_revision") or 0)
    ):
        raise HTTPException(status_code=409, detail="字段排序草案已更新，请刷新后重新审核")
    draft = global_field_order_draft(db)
    if (
        draft.get("status") != "ready"
        or int(draft.get("base_order_version") or 0) != expected_order_version
        or int(draft.get("mapping_version") or 0) != expected_mapping_version
        or int(draft.get("revision") or 0) != expected_draft_revision
    ):
        raise HTTPException(status_code=409, detail="全局排序草案已过期，请返回映射审核后重新生成")
    from features.workflow.field_workflow_executor import order_scope_metadata
    from features.product_detail.product_detail_service import save_category_order
    metadata = order_scope_metadata(db, task_id)
    if metadata["category_orders"]:
        expected_categories = payload.get("category_order_versions") or {}
        for category in metadata["category_orders"]:
            scope_key = f"{category['major']}\x1f{category['minor']}"
            if expected_categories.get(scope_key) != category["version"]:
                raise HTTPException(status_code=409, detail=f"{category['major']} / {category['minor']} 的排序已更新，请刷新后重新审核")
    task_keys = {item.casefold() for item in final_paths}
    from features.field_review.global_field_order_service import global_field_order
    from features.field_review.field_ordering_service import merge_field_order
    global_paths = list(global_field_order(db)["selected_paths"])
    if {item.casefold() for item in global_paths if item.casefold() in task_keys} != task_keys:
        raise HTTPException(status_code=409, detail="当前任务字段未完整进入全局排序草案")
    global_save_keys = {item.casefold() for item in metadata["global_save_paths"]}
    desired_global_paths = merge_field_order(global_paths, [item for item in final_paths if item.casefold() in global_save_keys])
    try:
        result = complete_order_review(path, final_paths)
        task.status = TaskStatus.RUNNING.value
        task.updated_at = datetime.now()
        for category in metadata["category_orders"]:
            keys = {item.casefold() for item in category["paths"]} | global_save_keys
            save_category_order(db, category["major"], category["minor"],
                                [item for item in final_paths if item.casefold() in keys],
                                expected_version=category["version"], expected_global_order_version=expected_order_version,
                                commit=False)
        replace_global_field_order(
            db,
            expected_version=expected_order_version,
            selected_paths=desired_global_paths,
            draft_revision=expected_draft_revision,
        )
    except (GlobalFieldOrderVersionConflict, GlobalFieldOrderDraftConflict) as error:
        db.rollback()
        save_order_review(path, existing)
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        db.rollback()
        save_order_review(path, existing)
        raise HTTPException(status_code=400, detail=str(error)) from error
    background_tasks.add_task(execute_task_background, task_id)
    publish_event(task_id, {"event": "task_resumed", "data": {"message": "字段排序审核通过"}})
    return {"message": "字段排序审核通过，任务已继续", "field_count": len(result["final_paths"])}


@router.post("/{task_id}/order-review/return-to-mapping")
def return_field_order_review_to_mapping(task_id: str, db: Session = Depends(get_db)):
    """从字段排序返回映射设置；保留映射草稿并使排序草案失效。"""
    from features.field_review.field_ordering_service import load_order_review
    from features.workflow.field_workflow_executor import order_review_path

    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
    if not snapshot or snapshot.task_type != TaskType.SKU_FIELD_REVIEW.value:
        raise HTTPException(status_code=400, detail="只有 SKU 字段审核任务支持返回映射设置")
    if task.status != TaskStatus.AWAITING_REVIEW.value:
        raise HTTPException(status_code=409, detail="只有待审核任务可以返回映射设置")
    path = order_review_path(task_id)
    try:
        order_payload = load_order_review(path)
        if order_payload.get("status") != "pending":
            raise ValueError("字段排序审核当前不是待审核状态")
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error

    archive_path = path.with_name(f"{path.stem}_before_mapping_return_{datetime.now():%Y%m%d_%H%M%S}{path.suffix}")
    path.replace(archive_path)
    try:
        review = reopen_mapping_review(db, task_id)
    except ValueError as error:
        archive_path.replace(path)
        raise HTTPException(status_code=409, detail=str(error)) from error
    mapping_step = db.query(TaskStep).filter(TaskStep.task_id == task_id, TaskStep.step == "review_mappings").first()
    order_step = db.query(TaskStep).filter(TaskStep.task_id == task_id, TaskStep.step == "review_order").first()
    if mapping_step:
        mapping_step.status, mapping_step.progress, mapping_step.message, mapping_step.error = "awaiting_review", 0, "请审核全部 SKU 的字段映射", None
    if order_step:
        order_step.status, order_step.progress, order_step.message, order_step.error = "pending", 0, "等待字段映射审核", None
    task.updated_at = datetime.now()
    db.commit()
    publish_event(task_id, {"event": "task_awaiting_review", "data": {"message": "已返回字段映射审核"}})
    return {"message": "已返回字段映射审核", "base_version": review.get("base_version"), "order_review_backup": str(archive_path)}


@router.post("/{task_id}/field-review/return-to-order")
def return_field_review_to_order(task_id: str, db: Session = Depends(get_db)):
    """从已生成的 SKU 字段审核产物返回字段排序，保留原人工顺序。"""
    from features.field_review.field_ordering_service import reopen_order_review
    from features.workflow.field_workflow_executor import order_review_path

    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
    if not snapshot or snapshot.task_type != TaskType.SKU_FIELD_REVIEW.value:
        raise HTTPException(status_code=400, detail="只有 SKU 字段审核任务支持返回字段排序")
    if task.status != TaskStatus.COMPLETED.value:
        raise HTTPException(status_code=409, detail="只有已完成的任务可以返回字段排序")
    try:
        from schemas.task import TaskMeetingReview
        meeting = db.get(TaskMeetingReview, task_id)
        if meeting and meeting.committed_json:
            from features.field_review.meeting_review_service import recover_committed, invalidate_receipt
            from features.workflow.field_workflow_executor import rebuild_order_review_from_mapping
            recover_committed(db, task_id)
            order_review = rebuild_order_review_from_mapping(db, task_id)
            invalidate_receipt(db, task_id)
        else:
            order_review = reopen_order_review(order_review_path(task_id))
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error

    order_step = db.query(TaskStep).filter(TaskStep.task_id == task_id, TaskStep.step == "review_order").first()
    artifact_step = db.query(TaskStep).filter(TaskStep.task_id == task_id, TaskStep.step == "generate_artifacts").first()
    if order_step:
        order_step.status, order_step.progress, order_step.message, order_step.error = "awaiting_review", 0, "请审核字段排序", None
    if artifact_step:
        artifact_step.status, artifact_step.progress, artifact_step.message, artifact_step.error = "pending", 0, "等待字段排序审核", None
    task.status = TaskStatus.AWAITING_REVIEW.value
    task.completed_at = None
    task.updated_at = datetime.now()
    task.result_file = None
    task.review_file = None
    snapshot.summary_json = None
    db.commit()
    publish_event(task_id, {"event": "task_awaiting_review", "data": {"message": "已返回字段排序审核"}})
    return {
        "message": "已返回字段排序审核",
        "task_status": TaskStatus.AWAITING_REVIEW.value,
        "order_review": {
            "status": order_review.get("status"),
            "field_count": len(order_review.get("suggested_paths") or []),
        },
    }


@router.get("/{task_id}/extraction-markdown")
def download_extraction_markdown(task_id: str, db: Session = Depends(get_db)):
    """下载 AI/OCR 共用的逐图严格 Markdown 审计产物。"""
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    artifact_path = settings.TASKS_DIR / f"{task_id}_extraction_markdown.zip"
    from features.review_data.field_task_artifacts import field_task_directory
    field_path = field_task_directory(task) / "zip" / "extraction_markdown.zip"
    if field_path.is_file():
        artifact_path = field_path
    if not artifact_path.is_file():
        raise HTTPException(status_code=404, detail="Markdown 提取产物不存在")
    from features.field_review.reviewed_markdown import reviewed_markdown_artifact
    artifact_path = reviewed_markdown_artifact(task_id, artifact_path)
    return FileResponse(
        path=str(artifact_path),
        filename=f"{task.name}_提取Markdown.zip",
        media_type="application/zip",
    )


@router.post("/{task_id}/review-excel")
def upload_review_excel(
    task_id: str,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    """上传人工审核后的单个 Excel 或 ZIP，并设为后续同步输入。"""

    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
    if (
        getattr(snapshot, "task_type", None) == TaskType.FILL_PARAMETERS.value
        and getattr(task, "status", None) == "running"
    ):
        raise HTTPException(status_code=409, detail="填写参数执行中不能替换审核表")

    task_review_dir = settings.EXPORTS_DIR / task_id
    task_review_dir.mkdir(parents=True, exist_ok=True)
    suffix = Path(str(file.filename or "")).suffix.lower()
    try:
        safe_filename = (
            sanitize_uploaded_review_archive_filename(file.filename)
            if suffix == ".zip"
            else sanitize_uploaded_review_filename(file.filename)
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error

    temporary_path = task_review_dir / f".upload-{uuid.uuid4().hex}{suffix}"

    try:
        with temporary_path.open("wb") as output:
            shutil.copyfileobj(file.file, output)
        if suffix == ".zip":
            try:
                review_path, details = extract_review_zip(temporary_path, task_review_dir)
            except ValueError as error:
                raise HTTPException(status_code=400, detail=str(error)) from error
            _set_task_review_input(task, review_path, db)
            return {
                "filename": safe_filename,
                "path": str(review_path),
                "size": temporary_path.stat().st_size,
                "row_count": sum(int(item["row_count"]) for item in details),
                "file_count": len(details),
                "files": details,
                "kind": "zip",
            }

        review_path = task_review_dir / safe_filename
        try:
            row_count = validate_review_workbook(temporary_path)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        temporary_path.replace(review_path)
        _set_task_review_input(task, review_path, db)
        return {
            "filename": safe_filename,
            "path": str(review_path),
            "size": review_path.stat().st_size,
            "row_count": row_count,
            "file_count": 1,
            "files": [{"filename": safe_filename, "row_count": row_count}],
            "kind": "xlsx",
        }
    except Exception:
        if temporary_path.exists():
            temporary_path.unlink()
        raise
    finally:
        if temporary_path.exists():
            temporary_path.unlink()
        file.file.close()


@router.post("/{task_id}/review-excels")
def upload_review_excel_directory(
    task_id: str,
    files: list[UploadFile] = File(...),
    db: Session = Depends(get_db),
):
    """上传浏览器所选审核目录中的全部 Excel，并设为批量同步输入。"""
    task = db.query(Task).filter(Task.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    snapshot = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == task_id).first()
    if (
        getattr(snapshot, "task_type", None) == TaskType.FILL_PARAMETERS.value
        and getattr(task, "status", None) == "running"
    ):
        raise HTTPException(status_code=409, detail="填写参数执行中不能替换审核表")

    task_review_dir = settings.EXPORTS_DIR / task_id
    task_review_dir.mkdir(parents=True, exist_ok=True)
    try:
        try:
            review_path, details = save_review_files(
                ((str(file.filename or ""), file.file) for file in files),
                task_review_dir,
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        _set_task_review_input(task, review_path, db)
        return {
            "filename": "审核表目录",
            "path": str(review_path),
            "size": sum(int(item["size"]) for item in details),
            "row_count": sum(int(item["row_count"]) for item in details),
            "file_count": len(details),
            "files": details,
            "kind": "directory",
        }
    finally:
        for file in files:
            file.file.close()
