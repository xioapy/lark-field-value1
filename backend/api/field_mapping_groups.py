"""V5 相似组工作台与版本 API。"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from database import get_db
from features.field_review.similarity_group_service import (
    MappingVersionConflict,
    commit_changes,
    current_mapping_version,
    group_detail,
    list_groups,
    list_versions,
    submitted_path_history,
    restore_version,
    suggest_groups,
    version_diff,
)
from features.field_review.mapping_review_v5_service import open_similarity_group_member_path
from features.field_review.ai_evidence_service import (
    evidence_artifact_path,
    effective_field_mapping,
    field_evidence,
    field_inventory,
    preview_field_impact,
)
from schemas.task import DetailSkuParameter


router = APIRouter(prefix="/api/field-mapping-groups", tags=["field-mapping-groups"])
version_router = APIRouter(prefix="/api/field-mapping-versions", tags=["field-mapping-versions"])


class CommitRequest(BaseModel):
    expected_version: int = Field(ge=0)
    changes: list[dict[str, Any]]
    source_task_id: str = ""


class RecommendationGroupRequest(BaseModel):
    id: str = ""
    major: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200)
    minors: list[str] = Field(min_length=2, max_length=500)


class GroupRulesRequest(BaseModel):
    expected_version: int = Field(ge=0)
    group_baseline: str
    minors: list[str] = Field(min_length=1, max_length=500)
    changes: list[dict[str, Any]] = Field(default_factory=list, max_length=5000)
    order_versions: dict[str, int]
    expected_global_order_version: int = Field(ge=0)
    paths: list[str] | None = None
    reset_order: bool = False


@router.get("/recommendation-category-groups/{group_id}/rules")
def get_group_rules(group_id: str, db: Session = Depends(get_db)):
    from features.field_review.category_group_rules import group_workbench
    try:
        return group_workbench(db, group_id)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.post("/recommendation-category-groups/{group_id}/rules/{operation}")
def update_group_rules(group_id: str, operation: Literal["preview", "commit"], body: GroupRulesRequest,
                       db: Session = Depends(get_db)):
    from features.field_review.category_group_rules import save_group_changes
    try:
        return save_group_changes(db, group_id, body.model_dump(exclude_none=True), preview=operation == "preview")
    except MappingVersionConflict as error:
        raise HTTPException(409, str(error)) from error
    except (ValueError, TypeError, KeyError) as error:
        raise HTTPException(400, str(error)) from error


@router.get("/recommendation-category-groups")
def recommendation_category_groups(db: Session = Depends(get_db)):
    from schemas.task import CategoryRecommendationGroup
    from features.field_review.category_recommendation_groups import serialize
    return {"items": [serialize(row) for row in db.query(CategoryRecommendationGroup).order_by(
        CategoryRecommendationGroup.major, CategoryRecommendationGroup.name).all()]}


@router.put("/recommendation-category-groups")
def save_recommendation_category_group(body: RecommendationGroupRequest, db: Session = Depends(get_db)):
    import json
    from schemas.task import CategoryRecommendationGroup
    from features.field_review.category_recommendation_groups import serialize
    major, name = body.major.strip(), body.name.strip()
    minors = list(dict.fromkeys(item.strip() for item in body.minors if item.strip()))
    allowed = {item["minor"] for item in get_category_scopes(db)["items"] if item["major"] == major}
    if not major or not name or len(minors) < 2 or not set(minors).issubset(allowed):
        raise HTTPException(400, "请选择同一大类下至少两个有效小类，并填写分组名称")
    row = db.get(CategoryRecommendationGroup, body.id) if body.id else None
    if body.id and not row:
        raise HTTPException(404, "分组不存在")
    if row and row.major != major:
        raise HTTPException(400, "不能更改分组所属大类")
    duplicate = db.query(CategoryRecommendationGroup).filter_by(major=major, name=name).first()
    if duplicate and (not row or duplicate.id != row.id):
        raise HTTPException(409, "该大类已有同名分组")
    row = row or CategoryRecommendationGroup(major=major)
    row.name, row.minors_json = name, json.dumps(minors, ensure_ascii=False)
    db.add(row)
    db.commit()
    return serialize(row)


class RestoreRequest(BaseModel):
    expected_version: int = Field(ge=1)
    confirm: bool = False


class ImpactPreviewRequest(BaseModel):
    expected_version: int = Field(ge=0)
    changes: list[dict[str, Any]]


@router.get("")
def get_groups(
    query: str = "",
    status: Literal["active", "archived"] = "active",
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    is_persistent: bool | None = None,
    db: Session = Depends(get_db),
):
    return list_groups(db, query=query, status=status, page=page, page_size=page_size, is_persistent=is_persistent)


@router.get("/suggestions")
def get_suggestions(
    source_path: str,
    exclude_group_id: str = "",
    db: Session = Depends(get_db),
):
    try:
        return {
            "source_path": source_path,
            "items": suggest_groups(db, source_path, exclude_group_id=exclude_group_id),
            "version": current_mapping_version(db),
        }
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.get("/ai/inventory")
def get_ai_inventory(
    scope: Literal["all", "global", "persistent", "major", "minor", "observed"] = "all",
    major: str = "", minor: str = "", query: str = "", cursor: str = "",
    limit: int = Query(50, ge=1, le=200), db: Session = Depends(get_db),
):
    try:
        return field_inventory(db, scope=scope, major=major, minor=minor,
                               query=query, cursor=cursor, limit=limit)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.get("/ai/evidence")
def get_ai_evidence(
    source_path: str, major: str = "", minor: str = "", cursor: str = "",
    limit: int = Query(50, ge=1, le=200), db: Session = Depends(get_db),
):
    try:
        return field_evidence(db, source_path=source_path, major=major, minor=minor,
                              cursor=cursor, limit=limit)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.get("/ai/effective")
def get_ai_effective(
    source_path: str, major: str, minor: str, db: Session = Depends(get_db),
):
    try:
        return effective_field_mapping(db, source_path=source_path, major=major, minor=minor)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.post("/ai/impact-preview")
def post_ai_impact_preview(request: ImpactPreviewRequest, db: Session = Depends(get_db)):
    try:
        return preview_field_impact(db, expected_version=request.expected_version,
                                    changes=request.changes)
    except MappingVersionConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.get("/inspection")
def inspect_field_mapping(
    query: str = "", source_path: str = "", major: str = "", minor: str = "",
    inventory_cursor: str = "", evidence_cursor: str = "",
    limit: int = Query(50, ge=1, le=200), db: Session = Depends(get_db),
):
    """One read-only view for the human evidence panel; AI uses the focused /ai/ APIs."""
    try:
        inventory = field_inventory(db, query=query, major=major, minor=minor,
                                    cursor=inventory_cursor, limit=limit) if query.strip() else None
        evidence = field_evidence(db, source_path=source_path, major=major, minor=minor,
                                  cursor=evidence_cursor, limit=limit) if source_path else None
        effective = effective_field_mapping(db, source_path=source_path, major=major,
                                            minor=minor) if source_path and major and minor else None
        return {"version": current_mapping_version(db), "inventory": inventory,
                "evidence": evidence, "effective": effective}
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.get("/evidence/{evidence_id}/{kind}")
def get_field_evidence_file(evidence_id: str, kind: Literal["image", "markdown"], db: Session = Depends(get_db)):
    row = db.get(DetailSkuParameter, evidence_id)
    if row is None:
        raise HTTPException(status_code=404, detail="证据不存在")
    path = evidence_artifact_path(row, kind)
    if path is None:
        raise HTTPException(status_code=404, detail="证据文件不存在或不可访问")
    media_type = "text/markdown; charset=utf-8" if kind == "markdown" else {
        ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
        ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp",
    }[path.suffix.casefold()]
    return FileResponse(path=str(path), media_type=media_type, content_disposition_type="inline")


@router.get("/categories")
def get_category_scopes(db: Session = Depends(get_db)):
    from schemas.task import CategoryMappingRule, ProductDetailCategoryOrder
    from features.detail_catalog.detail_path_index_service import effective_category_map
    category_map = effective_category_map(db)
    scope_counts: dict[tuple[str, str], int] = {}
    for scope in category_map.values():
        scope_counts[scope] = scope_counts.get(scope, 0) + 1
    scopes = set(category_map.values())
    scopes.update((rule.major_category, rule.minor_category) for rule in db.query(CategoryMappingRule).filter_by(status="active").all())
    scopes.update((row.major_category, row.minor_category) for row in db.query(ProductDetailCategoryOrder).all())
    items = [{"major": major, "minor": minor, "sku_count": scope_counts.get((major, minor), 0)}
             for major, minor in sorted(scopes) if major and minor]
    counts: dict[str, int] = {}
    for major, _minor in category_map.values():
        if major:
            counts[major] = counts.get(major, 0) + 1
    major_names = set(counts) | {major for major, _minor in scopes if major}
    return {
        "items": items,
        "majors": [{"major": major, "sku_count": counts.get(major, 0),
                    "minor_count": sum(item["major"] == major for item in items)}
                   for major in sorted(major_names)],
    }


@router.get("/categories/rules")
def get_category_rules(
    major: str,
    minor: str = "",
    db: Session = Depends(get_db),
    level: Literal["major", "minor"] = "minor",
):
    from features.field_review.category_rules_service import category_field_rules
    try:
        return category_field_rules(db, major, minor, level)
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@router.post("/categories/order")
def save_workbench_category_order(payload: dict[str, Any], db: Session = Depends(get_db)):
    from schemas.task import ProductDetailCategoryOrder
    from features.product_detail.product_detail_service import save_category_order, load_category_order
    from features.field_review.global_field_order_service import global_field_order
    try:
        major, minor = str(payload.get("major") or "").strip(), str(payload.get("minor") or "").strip()
        if not major or not minor:
            raise ValueError("必须指定大类和小类")
        order = global_field_order(db)
        if payload.get("reset"):
            current = load_category_order(db, major, minor)
            if payload.get("expected_version") != current["version"] or payload.get("expected_global_order_version") != order["version"]:
                raise MappingVersionConflict("排序已更新，请刷新后重试")
            row = db.query(ProductDetailCategoryOrder).filter_by(major_category=major, minor_category=minor).first()
            if row:
                updated = db.query(ProductDetailCategoryOrder).filter_by(id=row.id, version=current["version"]).update({"paths_json": "[]", "version": current["version"] + 1})
                if updated != 1:
                    raise MappingVersionConflict("排序已更新，请刷新后重试")
                db.commit()
            return load_category_order(db, major, minor, order["selected_paths"])
        paths = payload.get("paths")
        if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths) or len(set(paths)) != len(paths):
            raise ValueError("排序必须是无重复的字段路径数组")
        from features.shared.parameter_path import parse_parameter_path
        seen_groups = set()
        previous = None
        for path in paths:
            group = parse_parameter_path(path)[:2]
            if group != previous:
                if group in seen_groups:
                    raise ValueError("同一一级、二级下的字段必须保持连续")
                seen_groups.add(group)
                previous = group
        allowed = set(get_category_rules(major, minor, db)["order"]["paths"])
        if set(paths) != allowed:
            raise ValueError("排序必须包含当前全部字段")
        return save_category_order(db, major, minor, paths, expected_version=payload["expected_version"], expected_global_order_version=payload["expected_global_order_version"])
    except MappingVersionConflict as error:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (KeyError, TypeError, ValueError) as error:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.get("/{group_id}")
def get_group(group_id: str, db: Session = Depends(get_db)):
    try:
        return group_detail(db, group_id)
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.post("/{group_id}/members/{member_id}/open-path")
def open_group_member_path(
    group_id: str,
    member_id: str,
    payload: dict[str, Any],
    db: Session = Depends(get_db),
):
    try:
        return open_similarity_group_member_path(
            db,
            group_id=group_id,
            member_id=member_id,
            reveal=bool(payload.get("reveal")),
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.post("/commit")
def commit(request: CommitRequest, http_request: Request, db: Session = Depends(get_db)):
    if any(item.get("operation") == "set_group_locked" for item in request.changes):
        from api.global_ai_review import require_internal
        require_internal(http_request)
    try:
        return commit_changes(
            db,
            expected_version=request.expected_version,
            changes=request.changes,
            source_task_id=request.source_task_id,
            source_ip=http_request.client.host if http_request.client else "",
        )
    except MappingVersionConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@version_router.get("")
def get_versions(limit: int = Query(100, ge=1, le=500), db: Session = Depends(get_db)):
    return {"items": list_versions(db, limit), "current_version": current_mapping_version(db)}


@version_router.get("/path-history")
def get_submitted_path_history(
    source_path: str,
    major: str = "",
    minor: str = "",
    limit: int = Query(30, ge=1, le=100),
    db: Session = Depends(get_db),
):
    try:
        return {"items": submitted_path_history(db, source_path, limit, major, minor)}
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@version_router.get("/{version}/diff")
def get_version_diff(version: int, db: Session = Depends(get_db)):
    try:
        return version_diff(db, version)
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@version_router.post("/{version}/restore")
def restore(version: int, request: RestoreRequest, db: Session = Depends(get_db)):
    if not request.confirm:
        raise HTTPException(status_code=400, detail="恢复历史版本前必须先确认")
    try:
        return restore_version(db, target_version=version, expected_version=request.expected_version)
    except MappingVersionConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
