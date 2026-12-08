from __future__ import annotations

import json
import math
import re
import time
from collections import defaultdict
from datetime import datetime
from threading import Lock, Thread
from typing import Any, Iterable

from sqlalchemy.orm import Session

from database import SessionLocal
from models.task import Parameter
from schemas.task import (
    CategoryMappingRule,
    DetailCatalogCategoryIndex,
    DetailCatalogPathIndex,
    DetailCatalogPathIndexState,
    DetailSkuCategory,
    DetailSkuCategoryDecision,
    DetailSkuParameter,
    SimilarityGroup,
    SimilarityGroupMember,
)
from features.field_review.field_ordering_service import build_order_review
from features.shared.parameter_path import parse_parameter_path


ACTIVE = "active"
ACTION_MAP = "map"
INCREMENTAL_FULL_THRESHOLD = 0.20
_worker_lock = Lock()
_worker_running = False


def _state(db: Session) -> DetailCatalogPathIndexState:
    state = db.get(DetailCatalogPathIndexState, 1)
    if state is None:
        if db.info.get("detail_catalog_read_only"):
            return DetailCatalogPathIndexState(id=1, status="empty", active_generation=0)
        state = DetailCatalogPathIndexState(id=1)
        db.add(state)
        db.flush()
    return state


def effective_category_map(db: Session) -> dict[str, tuple[str, str]]:
    categories = {
        sku: (major, minor)
        for sku, major, minor in db.query(
            DetailSkuCategory.sku,
            DetailSkuCategory.major_category,
            DetailSkuCategory.minor_category,
        ).all()
    }
    for sku, major, minor in db.query(
        DetailSkuCategoryDecision.sku,
        DetailSkuCategoryDecision.major_category,
        DetailSkuCategoryDecision.minor_category,
    ).all():
        categories[sku] = (major, minor)
    return categories


def active_mapping_map(
    db: Session,
    category_scope: tuple[str, str] | None = None,
) -> dict[str, tuple[str, str]]:
    mapping = {
        source_key: (action or ACTION_MAP, target_path)
        for source_key, action, target_path in db.query(
            SimilarityGroupMember.source_key,
            SimilarityGroup.action,
            SimilarityGroup.target_path,
        ).join(
            SimilarityGroup,
            SimilarityGroup.id == SimilarityGroupMember.group_id,
        ).filter(
            SimilarityGroupMember.status == ACTIVE,
            SimilarityGroup.status == ACTIVE,
        ).all()
    }
    if category_scope:
        rules = db.query(CategoryMappingRule).filter(
            CategoryMappingRule.major_category == category_scope[0],
            CategoryMappingRule.status == ACTIVE,
        ).all()
        rules = [rule for rule in rules if (
            (rule.scope_level == "major" and not rule.minor_category)
            or (rule.scope_level == "minor" and rule.minor_category == category_scope[1])
        )]
        rules.sort(key=lambda rule: 0 if rule.scope_level == "major" else 1)
        for rule in rules:
            if rule.mode == "override":
                mapping[rule.source_key] = (rule.action or ACTION_MAP, rule.target_path or "")
            elif rule.mode == "disabled":
                mapping[rule.source_key] = (ACTION_MAP, rule.source_path)
    return mapping


def _decode_categories(value: str | None) -> set[tuple[str, str]]:
    try:
        raw = json.loads(value or "[]")
    except (TypeError, json.JSONDecodeError):
        return set()
    return {
        (str(item[0]), str(item[1]))
        for item in raw
        if isinstance(item, list) and len(item) == 2 and item[0] and item[1]
    }


def invalidate_path_index(
    db: Session,
    *,
    full: bool = False,
    categories: Iterable[tuple[str, str]] = (),
) -> None:
    state = _state(db)
    pending = _decode_categories(state.pending_categories_json)
    pending.update((major, minor) for major, minor in categories if major and minor)
    state.request_version += 1
    state.pending_full = bool(state.pending_full or full or state.active_generation <= 0)
    state.pending_categories_json = json.dumps(sorted(pending), ensure_ascii=False)
    state.status = "stale"
    state.error_message = None
    state.updated_at = datetime.now()


def invalidate_path_index_for_skus(db: Session, skus: Iterable[str]) -> None:
    categories = effective_category_map(db)
    invalidate_path_index(
        db,
        categories={categories[sku] for sku in set(skus) if sku in categories},
    )


def invalidate_path_index_for_mapping_diff(
    db: Session,
    before: dict[str, tuple[str, str]],
    after: dict[str, tuple[str, str]],
) -> bool:
    changed = {key for key in set(before) | set(after) if before.get(key) != after.get(key)}
    if not changed:
        return False
    affected_skus = {
        sku
        for sku, source_path in db.query(
            DetailSkuParameter.sku,
            DetailSkuParameter.source_path,
        ).distinct().all()
        if source_path.casefold() in changed
    }
    if not affected_skus:
        return False
    invalidate_path_index_for_skus(db, affected_skus)
    return True


def _resolved_rows_by_category(
    db: Session,
    selected: set[tuple[str, str]],
) -> tuple[dict[tuple[str, str], list[dict[str, Any]]], dict[tuple[str, str], int]]:
    categories = effective_category_map(db)
    category_skus: dict[tuple[str, str], list[str]] = defaultdict(list)
    for sku, category in categories.items():
        if category in selected:
            category_skus[category].append(sku)
    sku_category = {
        sku: category for category, skus in category_skus.items() for sku in skus
    }
    grouped_rows: dict[str, list[DetailSkuParameter]] = defaultdict(list)
    if sku_category:
        for row in db.query(DetailSkuParameter).filter(
            DetailSkuParameter.sku.in_(list(sku_category))
        ).order_by(DetailSkuParameter.sku, DetailSkuParameter.position).all():
            grouped_rows[row.sku].append(row)

    result: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for category, skus in category_skus.items():
        mapping = active_mapping_map(db, category)
        contexts: list[dict[str, Any]] = []
        resolved_by_path: dict[str, dict[str, Any]] = {}
        path_skus: dict[str, set[str]] = defaultdict(set)
        for sku in skus:
            parameters: list[Parameter] = []
            seen: set[str] = set()
            for row in grouped_rows.get(sku, []):
                match = mapping.get(row.source_path.casefold())
                standard_path = row.standard_path_override or (match[1] if match and match[0] == ACTION_MAP else "")
                if not standard_path:
                    continue
                key = standard_path.casefold()
                if key in seen:
                    continue
                try:
                    primary, secondary, name = parse_parameter_path(standard_path)
                except ValueError:
                    continue
                seen.add(key)
                parameters.append(Parameter(
                    一级=primary,
                    二级=secondary,
                    参数名称=name,
                    参数值=str(row.parameter_value or ""),
                ))
                resolved_by_path.setdefault(standard_path, {
                    "standard_path": standard_path,
                    "primary": primary,
                    "secondary": secondary,
                    "name": name,
                })
                path_skus[standard_path].add(sku)
            contexts.append({"sku": sku, "parameters": parameters})
        order = build_order_review("detail-catalog-index", contexts).get("suggested_paths") or []
        result[category] = [
            {**resolved_by_path[path], "sku_count": len(path_skus[path])}
            for path in order
            if path in resolved_by_path
        ]
    return result, {category: len(skus) for category, skus in category_skus.items()}


class _BorrowedSession:
    def __init__(self, db: Session):
        self.db = db

    def __enter__(self) -> Session:
        return self.db

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        return None


def rebuild_path_index(db_override: Session | None = None) -> dict[str, Any]:
    started = time.perf_counter()
    context = _BorrowedSession(db_override) if db_override is not None else SessionLocal()
    with context as db:
        state = _state(db)
        request_version = state.request_version
        active_generation = state.active_generation
        pending = _decode_categories(state.pending_categories_json)
        all_categories = set(effective_category_map(db).values())
        full = bool(
            state.pending_full
            or active_generation <= 0
            or not pending
            or len(pending) > max(1, math.ceil(len(all_categories) * INCREMENTAL_FULL_THRESHOLD))
        )
        selected = all_categories if full else (pending & all_categories)
        new_generation = active_generation + 1
        state.status = "building"
        state.updated_at = datetime.now()
        db.commit()

        try:
            built, sku_counts = _resolved_rows_by_category(db, selected)
            if not full and active_generation > 0:
                for row in db.query(DetailCatalogCategoryIndex).filter(
                    DetailCatalogCategoryIndex.generation == active_generation
                ).all():
                    category = (row.major_category, row.minor_category)
                    if category not in selected:
                        db.add(DetailCatalogCategoryIndex(
                            generation=new_generation,
                            major_category=row.major_category,
                            minor_category=row.minor_category,
                            sku_count=row.sku_count,
                        ))
                for row in db.query(DetailCatalogPathIndex).filter(
                    DetailCatalogPathIndex.generation == active_generation
                ).all():
                    category = (row.major_category, row.minor_category)
                    if category not in selected:
                        db.add(DetailCatalogPathIndex(
                            generation=new_generation,
                            major_category=row.major_category,
                            minor_category=row.minor_category,
                            standard_path=row.standard_path,
                            primary_title=row.primary_title,
                            secondary_title=row.secondary_title,
                            parameter_name=row.parameter_name,
                            position=row.position,
                            sku_count=row.sku_count,
                        ))
            for (major, minor), sku_count in sku_counts.items():
                db.add(DetailCatalogCategoryIndex(
                    generation=new_generation,
                    major_category=major,
                    minor_category=minor,
                    sku_count=sku_count,
                ))
                db.add_all([
                    DetailCatalogPathIndex(
                        generation=new_generation,
                        major_category=major,
                        minor_category=minor,
                        standard_path=item["standard_path"],
                        primary_title=item["primary"],
                        secondary_title=item["secondary"],
                        parameter_name=item["name"],
                        position=position,
                        sku_count=item["sku_count"],
                    )
                    for position, item in enumerate(built.get((major, minor), []), start=1)
                ])
            db.flush()
            state = _state(db)
            changed_during_build = state.request_version != request_version
            state.active_generation = new_generation
            state.built_request_version = request_version
            state.last_mode = "full" if full else "incremental"
            state.last_duration_ms = round((time.perf_counter() - started) * 1000)
            state.built_at = datetime.now()
            state.error_message = None
            state.pending_full = bool(changed_during_build and state.pending_full)
            if not changed_during_build:
                state.pending_full = False
                state.pending_categories_json = "[]"
            state.status = "stale" if changed_during_build else "ready"
            db.query(DetailCatalogCategoryIndex).filter(
                DetailCatalogCategoryIndex.generation != new_generation
            ).delete(synchronize_session=False)
            db.query(DetailCatalogPathIndex).filter(
                DetailCatalogPathIndex.generation != new_generation
            ).delete(synchronize_session=False)
            db.commit()
            return path_index_status(db)
        except Exception as error:
            db.rollback()
            state = _state(db)
            state.status = "failed"
            state.error_message = str(error)
            state.updated_at = datetime.now()
            db.commit()
            raise


def _rebuild_worker() -> None:
    global _worker_running
    try:
        while True:
            try:
                result = rebuild_path_index()
            except Exception:
                break
            if result["status"] != "stale":
                break
    finally:
        with _worker_lock:
            _worker_running = False


def schedule_path_index_rebuild() -> bool:
    global _worker_running
    with _worker_lock:
        if _worker_running:
            return False
        _worker_running = True
    Thread(target=_rebuild_worker, name="detail-path-index", daemon=True).start()
    return True


def path_index_status(db: Session) -> dict[str, Any]:
    state = _state(db)
    return {
        "status": state.status,
        "stale": state.status != "ready",
        "active_generation": state.active_generation,
        "last_mode": state.last_mode or "",
        "last_duration_ms": state.last_duration_ms,
        "built_at": state.built_at.isoformat() if state.built_at else "",
        "error": state.error_message or "",
    }


def _ensure_scheduled(db: Session) -> dict[str, Any]:
    status = path_index_status(db)
    if db.info.get("detail_catalog_read_only"):
        return status
    if status["status"] in {"empty", "stale", "failed"}:
        schedule_path_index_rebuild()
        status["status"] = "building" if status["active_generation"] <= 0 else status["status"]
    return status


def indexed_categories(db: Session) -> dict[str, Any]:
    index = _ensure_scheduled(db)
    grouped: dict[str, list[str]] = defaultdict(list)
    if index["active_generation"] > 0:
        for major, minor in db.query(
            DetailCatalogCategoryIndex.major_category,
            DetailCatalogCategoryIndex.minor_category,
        ).filter(
            DetailCatalogCategoryIndex.generation == index["active_generation"]
        ).order_by(
            DetailCatalogCategoryIndex.major_category,
            DetailCatalogCategoryIndex.minor_category,
        ).all():
            grouped[major].append(minor)
    return {
        "items": [{"major": major, "minors": minors} for major, minors in grouped.items()],
        "index": index,
    }


def source_names_by_path(db: Session, paths: Iterable[str]) -> dict[str, list[str]]:
    paths = list(set(paths))
    if not paths:
        return {}
    sources = db.query(SimilarityGroup.target_path, SimilarityGroupMember.source_path).join(
        SimilarityGroupMember, SimilarityGroupMember.group_id == SimilarityGroup.id,
    ).filter(
        SimilarityGroup.target_path.in_(paths),
        SimilarityGroup.status == ACTIVE,
        SimilarityGroup.action == ACTION_MAP,
        SimilarityGroupMember.status == ACTIVE,
        SimilarityGroupMember.is_canonical.is_(False),
    ).all()
    sources += db.query(DetailSkuParameter.standard_path_override, DetailSkuParameter.source_path).filter(
        DetailSkuParameter.standard_path_override.in_(paths),
    ).distinct().all()
    names: dict[str, set[str]] = defaultdict(set)
    for target, source in sources:
        try:
            _primary, _secondary, name = parse_parameter_path(source)
        except ValueError:
            continue
        names[target].add(name)
    return {path: sorted(values, key=str.casefold) for path, values in names.items()}


def indexed_path_options(
    db: Session,
    *,
    major: str,
    minor: str,
    level: str,
    primary: str = "",
    secondary: str = "",
    query: str = "",
) -> dict[str, Any]:
    index = _ensure_scheduled(db)
    rows: list[DetailCatalogPathIndex] = []
    if index["active_generation"] > 0:
        rows = db.query(DetailCatalogPathIndex).filter(
            DetailCatalogPathIndex.generation == index["active_generation"],
            DetailCatalogPathIndex.major_category == major,
            DetailCatalogPathIndex.minor_category == minor,
        ).order_by(DetailCatalogPathIndex.position).all()
    total_paths = len(rows)
    rows = [
        row for row in rows
        if (not primary or row.primary_title == primary)
        and (not secondary or row.secondary_title == secondary)
    ]
    source_names = source_names_by_path(db, (row.standard_path for row in rows)) if level == "name" else {}
    query_key = re.sub(r"\s+", "", str(query or "")).casefold()
    values: list[str] = []
    paths: list[dict[str, Any]] = []
    for row in rows:
        value = {
            "primary": row.primary_title,
            "secondary": row.secondary_title,
            "name": row.parameter_name,
        }.get(level)
        if value is None:
            raise ValueError("不支持的路径层级")
        aliases = source_names.get(row.standard_path, [])
        if query_key and not any(query_key in re.sub(r"\s+", "", name).casefold() for name in [value, *aliases]):
            continue
        if value not in values:
            values.append(value)
        if level == "name":
            paths.append({
                "standard_path": row.standard_path,
                "primary": row.primary_title,
                "secondary": row.secondary_title,
                "name": row.parameter_name,
                "source_names": aliases,
            })
    return {"items": values, "paths": paths, "total_paths": total_paths, "index": index}
