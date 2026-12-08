"""飞书结构检查 API。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from components.lark_client import LarkApiError, LarkClient


router = APIRouter(prefix="/api/lark", tags=["lark"])


class LarkInspectRequest(BaseModel):
    lark_url: str = Field(..., min_length=1)


def _field_name(field: dict[str, Any]) -> str:
    return str(field.get("field_name") or field.get("name") or "").strip()


def _field_type(field: dict[str, Any]) -> str:
    return str(field.get("type") or field.get("field_type") or "").lower()


def _normalize_field(field: dict[str, Any]) -> dict[str, Any]:
    name = _field_name(field)
    field_type = _field_type(field)
    primary = bool(
        field.get("is_primary")
        or field.get("is_primary_field")
        or field.get("primary")
    )
    read_only = bool(field.get("is_read_only") or field.get("read_only"))
    text_types = {"1", "text", "single_line_text", "multiline_text"}
    number_types = {"2", "number", "currency", "percent"}
    url_types = {"15", "url", "link"}
    return {
        "field_id": str(field.get("field_id") or field.get("id") or ""),
        "name": name,
        "type": field_type,
        "primary": primary,
        "writable": not read_only,
        "target_eligible": bool(name and field_type in text_types and not primary and not read_only),
        "sku_eligible": bool(name and field_type in text_types | number_types and not read_only),
        "path_eligible": bool(name and field_type in text_types | url_types and not read_only),
    }


def _normalize_view(view: dict[str, Any]) -> dict[str, str] | None:
    view_type = str(view.get("type") or view.get("view_type") or "").lower()
    if view_type not in {"1", "grid", "table"}:
        return None
    view_id = str(view.get("view_id") or view.get("id") or "")
    if not view_id:
        return None
    return {
        "view_id": view_id,
        "name": str(view.get("view_name") or view.get("name") or "表格视图"),
        "type": view_type,
    }


@router.post("/inspect")
def inspect_lark_base(request: LarkInspectRequest):
    """解析 Base URL 并返回数据表、表格视图及字段元数据。"""
    try:
        client = LarkClient()
        resolved = client.resolve_url(request.lark_url.strip())
        base_token = resolved.get("base_token") or resolved.get("app_token")
        if not base_token:
            raise LarkApiError("无法从 URL 解析 base_token")

        default_table_id = str(resolved.get("table_id") or "")
        default_view_id = str(resolved.get("view_id") or "")
        tables = []
        for raw_table in client.list_tables(str(base_token)):
            table_id = str(raw_table.get("table_id") or raw_table.get("id") or "")
            if not table_id:
                continue
            views = [
                item
                for item in (
                    _normalize_view(view)
                    for view in client.list_views(str(base_token), table_id)
                )
                if item is not None
            ]
            fields = [
                _normalize_field(field)
                for field in client.list_fields(str(base_token), table_id)
                if _field_name(field)
            ]
            tables.append(
                {
                    "table_id": table_id,
                    "name": str(raw_table.get("name") or raw_table.get("table_name") or table_id),
                    "views": views,
                    "fields": fields,
                }
            )
        return {
            "tables": tables,
            "default_table_id": default_table_id,
            "default_view_id": default_view_id,
        }
    except LarkApiError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except Exception as error:
        raise HTTPException(status_code=400, detail=f"读取飞书结构失败: {error}") from error
