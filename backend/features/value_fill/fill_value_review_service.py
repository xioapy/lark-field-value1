"""SKU 图片重跑的参数值差异审核草稿。"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config import settings
from models.task import Parameter
from features.shared.parameter_matcher import (
    cell_text, is_blank, normalize_parameter_key, parameter_key, split_exact_parameters,
)


class ValueReviewRevisionConflict(ValueError):
    pass


def value_review_path(task_id: str) -> Path:
    return settings.TASKS_DIR / f"{task_id}_fill_value_review.json"


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    os.replace(temporary, path)


def _row_id(context: dict[str, Any], field: str, kind: str) -> str:
    raw = "\x1f".join((str(context.get("table_id") or ""), str(context.get("record_id") or ""), field, kind))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def create_value_review(
    task_id: str,
    contexts: list[dict[str, Any]],
    audit_rows: list[dict[str, Any]],
    requested_skus: list[str],
    *,
    created_fields_by_table: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """基于已持久化提取结果生成一次审核；不会调用模型或写飞书。"""
    rows: list[dict[str, Any]] = []
    context_skus: set[str] = set()
    for context in contexts:
        sku = str(context.get("sku") or "")
        if sku not in requested_skus:
            continue
        context_skus.add(sku)
        created_fields = set((created_fields_by_table or {}).get(str(context.get("table_id") or ""), []))
        parameters = [item if isinstance(item, Parameter) else Parameter.model_validate(item) for item in context.get("parameters") or []]
        split = split_exact_parameters(parameters, context.get("target_fields") or [])
        decisions = {
            normalize_parameter_key(str(item.get("target_path") or "")).casefold(): item
            for item in context.get("v5_mapping_decisions") or [] if item.get("retained")
        }
        extracted_targets: set[str] = set()
        for field_name, parameter in split.exact.items():
            old_value = cell_text((context.get("fields") or {}).get(field_name))
            new_value = str(parameter.参数值).strip()
            if field_name in created_fields and not new_value:
                continue
            extracted_targets.add(field_name)
            decision = decisions.get(normalize_parameter_key(parameter_key(parameter)).casefold())
            source_path = str((decision or {}).get("source_path") or parameter_key(parameter))
            mapped = bool(decision and source_path.casefold() != str((decision or {}).get("target_path") or "").casefold())
            same = old_value == new_value
            rows.append({
                "id": _row_id(context, field_name, "extracted"), "kind": "same" if same else "extracted",
                "sku": sku, "table_id": context.get("table_id"), "table_name": context.get("table_name"),
                "view_id": context.get("view_id"), "view_name": context.get("view_name"), "record_id": context.get("record_id"),
                "source_image_path": context.get("path") or "",
                "parameter_image_path": (context.get("image_result") or {}).get("long_image_path") or "",
                "source_path": source_path, "target_field": field_name,
                "review_old_value": old_value, "proposed_value": new_value,
                "method": "global_mapping" if mapped else "exact",
                "reason": (f"V5 相似组：{source_path} → {field_name}" if mapped else "完整参数路径精确匹配"),
                "action": "noop" if same else "apply", "editable": not same,
            })
        for field_name in context.get("target_fields") or []:
            if field_name in extracted_targets or not is_blank((context.get("fields") or {}).get(field_name)):
                continue
            rows.append({
                "id": _row_id(context, field_name, "dash"), "kind": "dash", "sku": sku,
                "table_id": context.get("table_id"), "table_name": context.get("table_name"),
                "view_id": context.get("view_id"), "view_name": context.get("view_name"), "record_id": context.get("record_id"),
                "source_image_path": context.get("path") or "",
                "parameter_image_path": (context.get("image_result") or {}).get("long_image_path") or "",
                "source_path": "", "target_field": field_name, "review_old_value": "", "proposed_value": "-",
                "is_new_field": field_name in created_fields,
                "method": "empty_fallback", "reason": "本次重跑新建字段的空单元格补 -" if field_name in created_fields else "该 SKU 有识别值获批时补全剩余空白标准字段",
                "action": "apply", "editable": True,
            })

    failures: dict[str, str] = {}
    for sku in requested_skus:
        if sku not in context_skus:
            related = [row for row in audit_rows if str(row.get("sku") or "") == sku]
            failures[sku] = str((related[-1] if related else {}).get("reason") or "找图或识图未得到可审核参数")
    payload = {
        "version": 1, "task_id": task_id, "status": "pending", "revision": 0,
        "created_at": _now(), "updated_at": _now(), "rows": rows,
        "requested_skus": requested_skus, "failures": failures,
    }
    _atomic_write(value_review_path(task_id), payload)
    return payload


def load_value_review(task_id: str) -> dict[str, Any]:
    path = value_review_path(task_id)
    if not path.is_file():
        raise ValueError("参数值审核草稿不存在")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError("参数值审核草稿损坏") from error
    if payload.get("task_id") != task_id or not isinstance(payload.get("rows"), list):
        raise ValueError("参数值审核草稿与当前任务不匹配")
    return payload


def _effective_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    approved_records = {
        (row.get("table_id"), row.get("record_id") or row.get("sku")) for row in payload["rows"]
        if row.get("kind") == "extracted" and row.get("action") == "apply"
    }
    return [
        row for row in payload["rows"]
        if row.get("action") == "apply"
        and row.get("kind") in {"extracted", "dash"}
        and str(row.get("sku") or "") in (payload.get("requested_skus") or [])
        and (row.get("kind") != "dash" or row.get("is_new_field") or (row.get("table_id"), row.get("record_id") or row.get("sku")) in approved_records)
    ]


def value_review_response(payload: dict[str, Any], sku: str | None = None) -> dict[str, Any]:
    summaries = []
    for item_sku in payload.get("requested_skus") or []:
        sku_rows = [row for row in payload["rows"] if str(row.get("sku") or "") == item_sku]
        summaries.append({
            "sku": item_sku, "failed": item_sku in (payload.get("failures") or {}),
            "failure_reason": (payload.get("failures") or {}).get(item_sku, ""),
            "row_count": len(sku_rows), "change_count": sum(row.get("kind") == "extracted" for row in sku_rows),
            "new_count": sum(row.get("kind") == "extracted" and not row.get("review_old_value") for row in sku_rows),
            "dash_count": sum(row.get("kind") == "dash" for row in sku_rows),
        })
    effective = _effective_rows(payload)
    return {
        "task_id": payload["task_id"], "status": payload["status"], "revision": payload["revision"],
        "skus": summaries, "selected_sku": sku,
        "rows": [] if sku is None else [row for row in payload["rows"] if str(row.get("sku") or "") == sku],
        "summary": {
            "sku_count": len({str(row.get("sku") or "") for row in effective}),
            "field_count": sum(row.get("kind") == "extracted" for row in effective),
            "dash_count": sum(row.get("kind") == "dash" for row in effective),
            "failure_count": len(payload.get("failures") or {}),
        },
    }


def save_value_review(task_id: str, expected_revision: int, actions: dict[str, str], *, bulk_action: str | None = None, bulk_sku: str | None = None) -> dict[str, Any]:
    payload = load_value_review(task_id)
    if payload.get("status") != "pending":
        raise ValueError("参数值审核已确认，不能继续修改")
    if int(payload.get("revision", 0)) != expected_revision:
        raise ValueReviewRevisionConflict("审核草稿已被其他页面修改，请重新加载")
    rows_by_id = {str(row.get("id")): row for row in payload["rows"]}
    if bulk_action:
        for row in payload["rows"]:
            if row.get("editable") and (not bulk_sku or str(row.get("sku") or "") == bulk_sku):
                row["action"] = bulk_action
    for row_id, action in actions.items():
        row = rows_by_id.get(row_id)
        if row is None or not row.get("editable"):
            raise ValueError(f"审核行不存在或不可修改: {row_id}")
        row["action"] = action
    payload["revision"] = expected_revision + 1
    payload["updated_at"] = _now()
    _atomic_write(value_review_path(task_id), payload)
    return payload


def complete_value_review(task_id: str, expected_revision: int) -> dict[str, Any]:
    payload = load_value_review(task_id)
    if payload.get("status") != "pending":
        raise ValueError("参数值审核已经确认")
    if int(payload.get("revision", 0)) != expected_revision:
        raise ValueReviewRevisionConflict("审核草稿已被其他页面修改，请重新加载")
    payload["status"] = "completed"
    payload["revision"] = expected_revision + 1
    payload["completed_at"] = _now()
    payload["updated_at"] = _now()
    _atomic_write(value_review_path(task_id), payload)
    return payload


def approved_value_review_rows(task_id: str) -> list[dict[str, Any]]:
    payload = load_value_review(task_id)
    if payload.get("status") != "completed":
        raise ValueError("参数值审核尚未确认")
    return _effective_rows(payload)
