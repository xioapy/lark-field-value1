"""填写任务的 Markdown 续跑准备与子任务创建。"""

from __future__ import annotations

import json
import shutil
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import openpyxl
from sqlalchemy.orm import Session

from config import settings
from schemas.task import Task, TaskConfigSnapshot, TaskStep
from features.shared.parameter_matcher import normalize_sku


RESUMABLE_ERROR_CODES = {
    "FILL_MARKDOWN_FAILED",
    "IMAGE_MARKDOWN_PREPARE_FAILED",
}
AUDIT_SHEET = "精确匹配与异常"


@dataclass(frozen=True)
class ResumeMarkdownEntry:
    index: int
    sku: str
    category: str
    image_name: str
    markdown_file: str


@dataclass(frozen=True)
class FillMarkdownResumePreview:
    available: bool
    reason: str = ""
    source_task_id: str = ""
    start_sku: str = ""
    markdown_count: int = 0
    entries: tuple[ResumeMarkdownEntry, ...] = ()

    def public_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "reason": self.reason,
            "source_task_id": self.source_task_id,
            "start_sku": self.start_sku,
            "markdown_count": self.markdown_count,
        }


def _unavailable(task_id: str, reason: str) -> FillMarkdownResumePreview:
    return FillMarkdownResumePreview(available=False, source_task_id=task_id, reason=reason)


def _artifact_dir(task_id: str) -> Path:
    return settings.TASKS_DIR / f"{task_id}_extraction_markdown"


def _first_failed_sku(log_path: Path) -> str:
    workbook = openpyxl.load_workbook(log_path, read_only=True, data_only=True)
    try:
        if AUDIT_SHEET not in workbook.sheetnames:
            raise ValueError(f"填写日志缺少“{AUDIT_SHEET}”Sheet")
        sheet = workbook[AUDIT_SHEET]
        headers = [cell.value for cell in sheet[1]]
        required = ("SKU", "错误码")
        missing = [field for field in required if field not in headers]
        if missing:
            raise ValueError(f"填写日志缺少列：{'、'.join(missing)}")
        for row in sheet.iter_rows(min_row=2, values_only=True):
            values = dict(zip(headers, row))
            if str(values.get("错误码") or "").strip() in RESUMABLE_ERROR_CODES:
                sku = normalize_sku(values.get("SKU"))
                if sku:
                    return sku
    finally:
        workbook.close()
    raise ValueError("填写日志中没有可从 Markdown 续跑的失败 SKU")


def _entry_sku(entry: dict[str, Any]) -> str:
    explicit_sku = normalize_sku(entry.get("sku"))
    if explicit_sku:
        return explicit_sku
    image_name = Path(str(entry.get("image_name") or "")).name
    stem = Path(image_name).stem
    if stem.endswith("_long"):
        stem = stem[:-5]
    return normalize_sku(stem)


def _load_entries(artifact_dir: Path) -> list[ResumeMarkdownEntry]:
    manifest_path = artifact_dir / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError("Markdown 产物缺少 manifest.json")
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError("Markdown 产物清单无法读取") from error
    rows = payload.get("images") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError("Markdown 产物清单格式无效")

    entries: list[ResumeMarkdownEntry] = []
    seen_skus: set[str] = set()
    for raw in rows:
        if not isinstance(raw, dict) or str(raw.get("status") or "") != "completed":
            continue
        sku = _entry_sku(raw)
        markdown_file = Path(str(raw.get("markdown_file") or "")).name
        if not sku or not markdown_file or markdown_file == ".":
            raise ValueError("Markdown 产物缺少可唯一定位 SKU 的图片文件名")
        if sku in seen_skus:
            raise ValueError(f"Markdown 产物中 SKU 不唯一：{sku}")
        markdown_path = (artifact_dir / markdown_file).resolve()
        if not markdown_path.is_relative_to(artifact_dir.resolve()) or not markdown_path.is_file():
            raise ValueError(f"Markdown 文件不存在或路径不安全：{markdown_file}")
        seen_skus.add(sku)
        entries.append(
            ResumeMarkdownEntry(
                index=int(raw.get("index") or 0),
                sku=sku,
                category=str(raw.get("category") or "").strip(),
                image_name=str(raw.get("image_name") or "").strip(),
                markdown_file=markdown_file,
            )
        )
    return sorted(entries, key=lambda item: item.index)


def preview_fill_markdown_resume(
    task: Task,
    snapshot: TaskConfigSnapshot | None,
) -> FillMarkdownResumePreview:
    """返回源填写任务可续跑的 Markdown 范围，绝不修改任务或飞书。"""
    if not snapshot or snapshot.task_type != "fill_parameters":
        return _unavailable(task.id, "仅填写参数任务支持 Markdown 续跑")
    if task.status in {"running", "awaiting_review"}:
        return _unavailable(task.id, "任务执行中或等待映射审核，不能创建续跑任务")
    artifact_dir = _artifact_dir(task.id)
    if not artifact_dir.is_dir():
        return _unavailable(task.id, "源任务没有可用的 Markdown 提取产物")
    try:
        entries = _load_entries(artifact_dir)
        if snapshot.log_file and Path(snapshot.log_file).is_file():
            start_sku = _first_failed_sku(Path(snapshot.log_file))
            positions = [index for index, entry in enumerate(entries) if entry.sku == start_sku]
            if len(positions) != 1:
                return _unavailable(task.id, f"无法唯一定位失败 SKU 的 Markdown：{start_sku}")
            selected = tuple(entries[positions[0] :])
        elif task.status == "failed" and entries:
            # 识图完成、但在生成填写日志前失败时，复用全部已保存 Markdown。
            # 典型场景是映射审核检查点序列化失败，此时飞书尚未开始写值。
            start_sku = entries[0].sku
            selected = tuple(entries)
        else:
            return _unavailable(task.id, "源任务填写日志不存在")
    except Exception as error:
        return _unavailable(task.id, str(error))
    if not selected:
        return _unavailable(task.id, "失败 SKU 之后没有可续跑的 Markdown")
    return FillMarkdownResumePreview(
        available=True,
        source_task_id=task.id,
        start_sku=start_sku,
        markdown_count=len(selected),
        entries=selected,
    )


def _copy_review_input(source: Path, destination_root: Path) -> Path:
    destination_root.mkdir(parents=True, exist_ok=True)
    if source.is_file():
        target = destination_root / source.name
        shutil.copy2(source, target)
        return target
    if source.is_dir():
        target = destination_root / "审核表"
        shutil.copytree(source, target)
        return target
    raise ValueError("源任务审核表不存在")


def normalize_rerun_skus(values: list[str]) -> tuple[str, ...]:
    """标准化并保留用户首次输入顺序，防止同一 SKU 重复重跑。"""
    normalized: list[str] = []
    seen: set[str] = set()
    for value in values:
        sku = normalize_sku(value)
        if not sku or sku in seen:
            continue
        seen.add(sku)
        normalized.append(sku)
    if not normalized:
        raise ValueError("请至少输入一个有效 SKU")
    return tuple(normalized)


def resolve_inherited_fill_config(
    db: Session,
    source_snapshot: TaskConfigSnapshot,
) -> dict[str, Any]:
    """兼容三阶段任务：沿 source_task_id 找到 SKU 审核时的飞书字段配置。"""
    source_config = json.loads(source_snapshot.config_json or "{}")
    if source_config.get("fill_config"):
        return dict(source_config["fill_config"])
    cursor = str(source_config.get("source_task_id") or "")
    visited: set[str] = set()
    while cursor and cursor not in visited and len(visited) < 10:
        visited.add(cursor)
        upstream = db.query(TaskConfigSnapshot).filter(TaskConfigSnapshot.task_id == cursor).first()
        if not upstream:
            break
        upstream_config = json.loads(upstream.config_json or "{}")
        if upstream_config.get("fill_config"):
            return dict(upstream_config["fill_config"])
        cursor = str(upstream_config.get("source_task_id") or "")
    raise ValueError("来源任务链中缺少数据表、视图和图片路径字段配置")


def create_fill_sku_rerun_task(
    db: Session,
    source_task: Task,
    source_snapshot: TaskConfigSnapshot | None,
    skus: list[str],
    *,
    parameter_image_defaults: dict[str, Any] | None = None,
    image_model_defaults: dict[str, Any] | None = None,
    manual_image_selection: dict[str, Any] | None = None,
    record_ids: list[str] | None = None,
) -> Task:
    """创建只重新找图/识图指定 SKU 的填写子任务。"""
    from features.workflow.fill_artifact_service import _publish_lock, validate_rerun_slot
    with _publish_lock:
        if not source_snapshot or source_snapshot.task_type != "fill_parameters":
            raise ValueError("仅填写参数任务支持按 SKU 重新找图")
        if source_task.status in {"running", "awaiting_review"}:
            raise ValueError("任务执行中或等待映射审核，不能创建按 SKU 重跑任务")
        normalized_skus = normalize_rerun_skus(skus)
        validate_rerun_slot(db, source_task.id, normalized_skus, record_ids=record_ids)
        source_config = json.loads(source_snapshot.config_json or "{}")
        if source_config.get("extraction_method") != "markdown":
            raise ValueError("填写参数仅支持 Markdown 中转提取")
        source_config["fill_config"] = resolve_inherited_fill_config(db, source_snapshot)

        child_id = str(uuid.uuid4())
        child_name = f"{source_task.name}_SKU重跑_{datetime.now():%Y%m%d%H%M%S}"
        task_root = settings.EXPORTS_DIR / child_id
        try:
            # 续跑子任务也可作为来源；但图片路径修复场景必须重新找图，不能继承 Markdown。
            child_config = dict(source_config)
            child_config.pop("resume_from_markdown", None)
            child_config.pop("rerun_by_skus", None)
            child_config.pop("parameter_chart_followup", None)
            child_config["rerun_by_skus"] = {
                "source_task_id": source_task.id,
                "source_task_name": source_task.name,
                "skus": list(normalized_skus),
            }
            if manual_image_selection:
                child_config["rerun_by_skus"]["manual_image_selection"] = manual_image_selection
            if record_ids:
                child_config["rerun_by_skus"]["record_ids"] = list(record_ids)
            child_config["value_review_required"] = True
            if parameter_image_defaults:
                child_config.update(parameter_image_defaults)
            if image_model_defaults:
                current_models = dict(child_config.get("model_settings") or {})
                current_models["image_extraction"] = image_model_defaults
                child_config["model_settings"] = current_models
            child = Task(
                id=child_id,
                name=child_name,
                status="pending",
                sku_file=source_task.sku_file,
                add_field_file=source_task.add_field_file,
                lark_url=source_task.lark_url,
                sku_image_mode=source_task.sku_image_mode,
                lark_image_mode=source_task.lark_image_mode,
                model=source_task.model,
            )
            db.add(child)
            db.add(
                TaskConfigSnapshot(
                    task_id=child_id,
                    task_type="fill_parameters",
                    config_json=json.dumps(child_config, ensure_ascii=False),
                )
            )
            for step in (
                "read_records",
                "image_process",
                "extract",
                "review_mappings",
                "prepare_fields",
                "review_values",
                "fill_values",
                "fill_empty_values",
                "generate_fill_log",
            ):
                db.add(TaskStep(task_id=child_id, step=step, status="pending", progress=0))
            db.commit()
            db.refresh(child)
            return child
        except Exception:
            db.rollback()
            shutil.rmtree(task_root, ignore_errors=True)
            raise


def create_fill_markdown_resume_task(
    db: Session,
    source_task: Task,
    source_snapshot: TaskConfigSnapshot,
    preview: FillMarkdownResumePreview,
) -> Task:
    """复制填写配置及必要产物，创建不覆盖源任务审计的续跑子任务。"""
    if not preview.available:
        raise ValueError(preview.reason or "源任务不可续跑")
    source_config = json.loads(source_snapshot.config_json or "{}")
    child_id = str(uuid.uuid4())
    child_name = f"{source_task.name}_续跑_{datetime.now():%Y%m%d%H%M%S}"
    task_root = settings.EXPORTS_DIR / child_id
    resume_dir = settings.TASKS_DIR / f"{child_id}_resume_markdown"
    try:
        resume_dir.mkdir(parents=True, exist_ok=False)
        source_dir = _artifact_dir(source_task.id)
        copied_entries: list[dict[str, Any]] = []
        for entry in preview.entries:
            shutil.copy2(source_dir / entry.markdown_file, resume_dir / entry.markdown_file)
            copied_entries.append(asdict(entry))
        (resume_dir / "manifest.json").write_text(
            json.dumps({"images": copied_entries}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        resume_config = {
            "source_task_id": source_task.id,
            "source_task_name": source_task.name,
            "start_sku": preview.start_sku,
            "markdown_count": preview.markdown_count,
            "artifact_dir": str(resume_dir),
            "entries": copied_entries,
        }
        child_config = {**source_config, "resume_from_markdown": resume_config}
        child = Task(
            id=child_id,
            name=child_name,
            status="pending",
            sku_file=source_task.sku_file,
            add_field_file=source_task.add_field_file,
            lark_url=source_task.lark_url,
            sku_image_mode=source_task.sku_image_mode,
            lark_image_mode=source_task.lark_image_mode,
            model=source_task.model,
        )
        db.add(child)
        db.add(
            TaskConfigSnapshot(
                task_id=child_id,
                task_type="fill_parameters",
                config_json=json.dumps(child_config, ensure_ascii=False),
            )
        )
        for step in (
            "read_records",
            "image_process",
            "extract",
            "review_mappings",
            "prepare_fields",
            "fill_values",
            "fill_empty_values",
            "generate_fill_log",
        ):
            db.add(TaskStep(task_id=child_id, step=step, status="pending", progress=0))
        db.commit()
        db.refresh(child)
        return child
    except Exception:
        db.rollback()
        shutil.rmtree(task_root, ignore_errors=True)
        shutil.rmtree(resume_dir, ignore_errors=True)
        raise
