"""V5 审核暂停期间填写上下文的持久化。"""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

from config import settings
from models.task import Parameter


def pending_fill_path(task_id: str) -> Path:
    return settings.TASKS_DIR / f"{task_id}_pending_fill.json"


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _serializable_context(context: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "table_id", "table_name", "view_id", "view_name", "record_id", "sku", "path",
        "fields", "target_fields", "field_metadata", "sku_field", "path_field",
        "fill_source_ids", "v5_mapping_decisions", "image_result",
        "value_override_key", "major_category", "minor_category",
    )
    result = {key: context.get(key) for key in keys}
    result["parameters"] = [
        item.model_dump(mode="json") if isinstance(item, Parameter) else item
        for item in context.get("parameters", [])
    ]
    return result


def save_pending_fill(
    task_id: str,
    *,
    contexts: list[dict[str, Any]],
    audit_rows: list[dict[str, Any]],
    summary: dict[str, Any],
    markdown_artifact_available: bool,
) -> Path:
    path = pending_fill_path(task_id)
    _atomic_json(path, {
        "version": 1,
        "task_id": task_id,
        "contexts": [_serializable_context(context) for context in contexts],
        "audit_rows": audit_rows,
        "summary": summary,
        "markdown_artifact_available": markdown_artifact_available,
    })
    return path


def load_pending_fill(task_id: str) -> dict[str, Any]:
    path = pending_fill_path(task_id)
    if not path.is_file():
        raise ValueError("待审核填写产物不存在，无法继续任务")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError("待审核填写产物损坏，无法继续任务") from error
    if payload.get("task_id") != task_id or not isinstance(payload.get("contexts"), list):
        raise ValueError("待审核填写产物与当前任务不匹配")
    for context in payload["contexts"]:
        context["parameters"] = [Parameter.model_validate(item) for item in context.get("parameters", [])]
    return payload
