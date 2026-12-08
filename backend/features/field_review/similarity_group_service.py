"""V5 全局相似组、确定性检索、版本与映射碰撞解析。"""

from __future__ import annotations

import json
import re
import uuid
from difflib import SequenceMatcher
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from types import SimpleNamespace
from typing import Any, Iterable

try:
    import jieba
except ImportError:  # 安装脚本完成前/最小测试环境的确定性降级。
    class _FallbackTokenizer:
        def add_word(self, _word: str) -> None:
            return None

        def lcut_for_search(self, sentence: str, HMM: bool = True) -> list[str]:  # noqa: N803
            del HMM
            return [sentence, *list(sentence)] if sentence else []

    class _FallbackJieba:
        Tokenizer = _FallbackTokenizer

        @staticmethod
        def lcut_for_search(sentence: str, HMM: bool = True) -> list[str]:  # noqa: N803
            return _FallbackTokenizer().lcut_for_search(sentence, HMM=HMM)

    jieba = _FallbackJieba()  # type: ignore[assignment]

try:
    from rapidfuzz import fuzz, process
except ImportError:
    class _FallbackFuzz:
        @staticmethod
        def ratio(left: str, right: str) -> float:
            return SequenceMatcher(None, left, right).ratio() * 100

        @staticmethod
        def token_ratio(left: str, right: str) -> float:
            return SequenceMatcher(None, " ".join(sorted(left.split())), " ".join(sorted(right.split()))).ratio() * 100

    class _FallbackProcess:
        @staticmethod
        def extract(query: str, choices: dict[str, str], *, scorer: Any, limit: int = 5):
            return sorted(
                ((value, scorer(query, value), key) for key, value in choices.items()),
                key=lambda item: item[1],
                reverse=True,
            )[:limit]

    fuzz = _FallbackFuzz()  # type: ignore[assignment]
    process = _FallbackProcess()  # type: ignore[assignment]
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session, joinedload

from models.task import Parameter
from schemas.task import (
    CategoryParameterTransformRule,
    CategoryMappingRule,
    GlobalFieldMapping,
    MappingVersion,
    MappingVersionChange,
    DetailSkuParameter,
    SimilarityFeature,
    SimilarityGroup,
    SimilarityGroupMember,
)
from features.review_data.mapping_excel import normalize_mapping_path
from features.shared.parameter_matcher import normalize_sku, parameter_key
from features.shared.parameter_path import parse_parameter_path


ACTIVE = "active"
ARCHIVED = "archived"
ACTION_MAP = "map"
ACTION_DELETE = "delete"
LEVEL_WEIGHTS = (0.20, 0.30, 0.50)
SPACE_RE = re.compile(r"[\s\-_—/\\:：,，;；()（）\[\]【】]+")
IMAGE_SOURCE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}


class MappingVersionConflict(ValueError):
    pass


class DuplicateSourcePathError(ValueError):
    def __init__(self, path: str, values: list[str], context: str = ""):
        self.path = path
        self.values = values
        self.context = context
        prefix = f"{context}：" if context else ""
        super().__init__(f"{prefix}映射前存在重复参数路径 {path}；值：{' | '.join(values)}")


@dataclass(frozen=True)
class MappingResolution:
    parameters: list[Parameter]
    new_paths: list[str]
    collisions: list[dict[str, Any]]
    removals: list[dict[str, Any]]
    targets_by_source: dict[str, str]
    decisions: list[dict[str, Any]]


@lru_cache(maxsize=200_000)
def _normalize_full_path_text(value: str) -> str:
    path = normalize_mapping_path(value)
    if len(parse_parameter_path(path)) != 3:
        raise ValueError(f"V5 全局映射只接受完整三级路径：{value}")
    return path


def normalize_full_path(value: object) -> str:
    return _normalize_full_path_text(str(value or ""))


def warm_similarity_tokenizer() -> None:
    """服务启动时准备分词词典，避免首次打开推荐时付出初始化开销。"""
    initialize = getattr(jieba, "initialize", None)
    if callable(initialize):
        initialize()


def _path_level_count(value: object) -> int:
    try:
        return len(parse_parameter_path(value))
    except ValueError:
        return 0


def current_mapping_version(db: Session) -> int:
    return int(db.query(func.max(MappingVersion.version)).scalar() or 0)


def runtime_mapping_snapshot(db: Session) -> dict[str, Any]:
    """冻结任务运行时所需的最小映射状态，避免后续全局版本变化影响已审核任务。"""
    members = db.query(SimilarityGroupMember).options(
        joinedload(SimilarityGroupMember.group)
    ).filter(SimilarityGroupMember.status == ACTIVE).all()
    category_rules = db.query(CategoryMappingRule).filter(CategoryMappingRule.status == ACTIVE).all()
    return {
        "version": current_mapping_version(db),
        "members": [{
            "id": member.id,
            "group_id": member.group_id,
            "source_key": member.source_key,
            "priority": member.priority,
            "target_key": member.group.target_key,
            "target_path": member.group.target_path,
            "action": member.group.action or ACTION_MAP,
            "is_persistent": bool(member.group.is_persistent),
            "delete_reason": member.group.delete_reason or "",
        } for member in members if member.group.status == ACTIVE],
        "category_rules": [{
            "id": rule.id,
            "major_category": rule.major_category,
            "minor_category": rule.minor_category,
            "scope_level": rule.scope_level or "minor",
            "origin": rule.origin or "manual",
            "source_path": rule.source_path,
            "source_key": rule.source_key,
            "mode": rule.mode,
            "target_path": rule.target_path or "",
            "target_key": rule.target_key or "",
            "action": rule.action or ACTION_MAP,
            "priority": rule.priority,
            "updated_at": rule.updated_at.isoformat() if rule.updated_at else "",
        } for rule in category_rules],
    }


def _group_json(group: SimilarityGroup) -> dict[str, Any]:
    return {
        "id": group.id,
        "target_path": group.target_path,
        "target_key": group.target_key,
        "action": group.action or ACTION_MAP,
        "is_persistent": bool(group.is_persistent),
        "is_locked": bool(group.is_locked),
        "delete_reason": group.delete_reason or "",
        "status": group.status,
        "note": group.note or "",
    }


def _member_json(member: SimilarityGroupMember) -> dict[str, Any]:
    return {
        "id": member.id,
        "group_id": member.group_id,
        "source_path": member.source_path,
        "source_key": member.source_key,
        "priority": member.priority,
        "is_canonical": bool(member.is_canonical),
        "status": member.status,
        "source_task_id": member.source_task_id or "",
        "first_category": member.first_category or "",
        "first_sku": member.first_sku or "",
        "hit_count": int(member.hit_count or 0),
        "source_file": member.source_file or "",
        "first_parameter_value": member.first_parameter_value or "",
        "note": member.note or "",
    }


def _change(
    db: Session,
    version: int,
    entity_type: str,
    entity_id: str,
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
) -> None:
    if before == after:
        return
    db.add(MappingVersionChange(
        version=version,
        entity_type=entity_type,
        entity_id=entity_id,
        before_json=json.dumps(before, ensure_ascii=False) if before is not None else None,
        after_json=json.dumps(after, ensure_ascii=False) if after is not None else None,
    ))


def _next_version(
    db: Session,
    *,
    expected_version: int,
    action: str,
    summary: dict[str, Any],
    source_task_id: str = "",
    source_file: str = "",
) -> int:
    actual = current_mapping_version(db)
    if actual != int(expected_version):
        raise MappingVersionConflict(
            f"全局映射版本已从 {expected_version} 更新为 {actual}，请刷新后重试"
        )
    version = actual + 1
    db.add(MappingVersion(
        version=version,
        action=action,
        summary_json=json.dumps(summary, ensure_ascii=False),
        source_task_id=source_task_id or None,
        source_file=source_file or None,
    ))
    db.flush()
    return version


def _text(value: str) -> str:
    return SPACE_RE.sub("", str(value or "").strip().casefold())


@lru_cache(maxsize=200_000)
def _ngrams(value: str) -> frozenset[str]:
    value = _text(value)
    if len(value) <= 1:
        return frozenset({value}) if value else frozenset()
    result = {value[index:index + 2] for index in range(len(value) - 1)}
    if len(value) >= 3:
        result.update(value[index:index + 3] for index in range(len(value) - 2))
    return frozenset(result)


@lru_cache(maxsize=200_000)
def _tokens(value: str) -> frozenset[str]:
    value = _text(value)
    if not value:
        return frozenset()
    return frozenset(
        token.strip().casefold()
        for token in jieba.lcut_for_search(value, HMM=True)
        if token.strip()
    )


def _features_for_path(path: str) -> list[tuple[int, str, str]]:
    result: list[tuple[int, str, str]] = []
    for level, part in enumerate(parse_parameter_path(normalize_full_path(path)), start=1):
        result.extend((level, "token", token) for token in _tokens(part))
        result.extend((level, "ngram", gram) for gram in _ngrams(part))
    return result


def rebuild_member_features(db: Session, member: SimilarityGroupMember) -> None:
    db.query(SimilarityFeature).filter(SimilarityFeature.member_id == member.id).delete(
        synchronize_session=False
    )
    if member.status != ACTIVE:
        return
    for level, feature_type, feature in sorted(set(_features_for_path(member.source_path))):
        db.add(SimilarityFeature(
            member_id=member.id,
            level=level,
            feature_type=feature_type,
            feature=feature,
        ))


def _ensure_canonical(db: Session, group: SimilarityGroup) -> SimilarityGroupMember:
    existing = db.query(SimilarityGroupMember).filter(
        SimilarityGroupMember.source_key == group.target_key,
        SimilarityGroupMember.status == ACTIVE,
    ).first()
    if existing and existing.group_id != group.id:
        raise ValueError("统一目标已经是其他相似组的成员，请使用合并操作")
    if existing is None:
        existing = SimilarityGroupMember(
            group_id=group.id,
            source_path=group.target_path,
            source_key=group.target_key,
            priority=None,
            is_canonical=True,
            status=ACTIVE,
        )
        db.add(existing)
        db.flush()
    else:
        existing.is_canonical = True
        existing.priority = None
        existing.status = ACTIVE
    rebuild_member_features(db, existing)
    return existing


def _assign_member(
    db: Session,
    *,
    group: SimilarityGroup,
    source_path: object,
    source_task_id: str = "",
    values: dict[str, Any] | None = None,
    member: SimilarityGroupMember | None = None,
) -> tuple[SimilarityGroupMember, dict[str, Any] | None]:
    """Create, restore, or move one source without leaving an unmapped gap."""
    source = normalize_full_path(source_path)
    source_key = source.casefold()
    active = db.query(SimilarityGroupMember).filter(
        SimilarityGroupMember.source_key == source_key,
        SimilarityGroupMember.status == ACTIVE,
    ).first()
    if active and (member is None or active.id != member.id):
        raise ValueError(f"原路径已经属于相似组：{source}")

    if member is None:
        member = db.query(SimilarityGroupMember).filter(
            SimilarityGroupMember.source_key == source_key,
            SimilarityGroupMember.status == ARCHIVED,
        ).order_by(
            SimilarityGroupMember.updated_at.desc(),
            SimilarityGroupMember.created_at.desc(),
        ).first()
    before = _member_json(member) if member else None
    if group.is_locked or (member and member.group and member.group.is_locked):
        raise ValueError("人工固定规则需先单独解除固定，才能更改成员范围")
    raw = values or {}
    if member is None:
        member = SimilarityGroupMember(
            source_path=source,
            source_key=source_key,
            hit_count=0,
        )
        db.add(member)
    member.group_id = group.id
    member.source_path = source
    member.source_key = source_key
    member.priority = (
        int(raw["priority"]) if raw.get("priority") not in (None, "") else None
    )
    member.is_canonical = source_key == group.target_key
    member.status = ACTIVE
    member.source_task_id = source_task_id or member.source_task_id or None
    for field in (
        "first_category", "first_sku", "source_file", "first_parameter_value", "note",
    ):
        value = str(raw.get(field) or "")
        if value:
            setattr(member, field, value)
    member.updated_at = datetime.now()
    db.flush()
    return member, before


def ensure_v5_migrated(db: Session) -> dict[str, int]:
    """幂等迁移 V4 当前规则；前缀规则只归档，不进入 V5 运行时。"""
    if current_mapping_version(db) > 0:
        return {"groups": db.query(SimilarityGroup).count(), "members": db.query(SimilarityGroupMember).count()}

    old_rows = db.query(GlobalFieldMapping).all()
    enabled_full = [
        row for row in old_rows
        if row.status == "enabled" and _path_level_count(row.source_path) == 3
        and _path_level_count(row.target_path) == 3
    ]
    targets_by_source: dict[str, set[str]] = defaultdict(set)
    for row in enabled_full:
        targets_by_source[normalize_full_path(row.source_path).casefold()].add(
            normalize_full_path(row.target_path).casefold()
        )
    conflicts = {key for key, targets in targets_by_source.items() if len(targets) > 1}

    groups: dict[str, SimilarityGroup] = {}
    for row in enabled_full:
        source = normalize_full_path(row.source_path)
        target = normalize_full_path(row.target_path)
        if source.casefold() in conflicts:
            continue
        group = groups.get(target.casefold())
        if group is None:
            group = SimilarityGroup(
                target_path=target,
                target_key=target.casefold(),
                action=ACTION_MAP,
                status=ACTIVE,
                note="由 V4 完整路径规则迁移",
            )
            db.add(group)
            db.flush()
            groups[target.casefold()] = group
            _ensure_canonical(db, group)
        existing = db.query(SimilarityGroupMember).filter(
            SimilarityGroupMember.source_key == source.casefold()
        ).first()
        if existing is None:
            member = SimilarityGroupMember(
                group_id=group.id,
                source_path=source,
                source_key=source.casefold(),
                priority=None,
                is_canonical=source.casefold() == target.casefold(),
                status=ACTIVE,
                source_task_id=row.source_task_id,
                first_category=row.category,
                first_sku=row.first_sku,
                hit_count=row.hit_count or 0,
                source_file=row.source_file,
                note=row.note,
            )
            db.add(member)
            db.flush()
            rebuild_member_features(db, member)

    archived_prefixes = 0
    for row in old_rows:
        if _path_level_count(row.source_path) == 3:
            continue
        archived_prefixes += 1
        row.status = "disabled"
        marker = "V5 迁移：一级/二级前缀规则归档停用"
        row.note = f"{row.note}；{marker}" if row.note else marker

    db.add(MappingVersion(
        version=1,
        action="v5_migration_baseline",
        summary_json=json.dumps({
            "groups": len(groups),
            "members": db.query(SimilarityGroupMember).count(),
            "archived_prefixes": archived_prefixes,
            "conflicts": len(conflicts),
        }, ensure_ascii=False),
    ))
    db.commit()
    return {
        "groups": len(groups),
        "members": db.query(SimilarityGroupMember).count(),
        "archived_prefixes": archived_prefixes,
        "conflicts": len(conflicts),
    }


def list_groups(
    db: Session,
    *,
    query: str = "",
    status: str = ACTIVE,
    page: int = 1,
    page_size: int = 50,
    is_persistent: bool | None = None,
) -> dict[str, Any]:
    base = db.query(SimilarityGroup)
    if status:
        base = base.filter(SimilarityGroup.status == status)
    if is_persistent is not None:
        base = base.filter(SimilarityGroup.is_persistent == is_persistent)
    if query.strip():
        pattern = f"%{query.strip().casefold()}%"
        group_ids = db.query(SimilarityGroupMember.group_id).filter(
            SimilarityGroupMember.source_key.like(pattern)
        )
        if status in {ACTIVE, ARCHIVED}:
            group_ids = group_ids.filter(SimilarityGroupMember.status == status)
        base = base.filter(
            (SimilarityGroup.target_key.like(pattern)) | (SimilarityGroup.id.in_(group_ids))
        )
    total = base.count()
    groups = base.order_by(SimilarityGroup.target_key).offset((page - 1) * page_size).limit(page_size).all()
    items = []
    for group in groups:
        active_members = [item for item in group.members if item.status == ACTIVE]
        items.append({
            **_group_json(group),
            "member_count": len(active_members),
            "ranked_count": sum(item.priority is not None for item in active_members),
        })
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "version": current_mapping_version(db),
    }


def group_detail(db: Session, group_id: str) -> dict[str, Any]:
    group = db.query(SimilarityGroup).options(joinedload(SimilarityGroup.members)).filter(
        SimilarityGroup.id == group_id
    ).first()
    if group is None:
        raise ValueError("相似组不存在")
    members = [_member_json(item) for item in group.members if item.status == ACTIVE]
    members.sort(key=lambda item: (
        not item["is_canonical"],
        item["priority"] is None,
        item["priority"] or 0,
        item["source_key"],
    ))
    ordinary = [item for item in members if not item["is_canonical"]]
    sample_candidates = ordinary or [item for item in members if item["is_canonical"]]
    sample_candidates.sort(key=lambda item: (
        item["priority"] is None,
        item["priority"] or 0,
        next(
            (
                member.created_at or datetime.max
                for member in group.members
                if member.id == item["id"]
            ),
            datetime.max,
        ),
        item["source_key"],
    ))
    canonical_sample = sample_candidates[0] if sample_candidates else None
    return {
        **_group_json(group),
        "members": members,
        "canonical_sample": canonical_sample,
        "version": current_mapping_version(db),
    }


def capture_first_parameter_samples(
    db: Session,
    observations: Iterable[dict[str, Any]],
) -> int:
    """只补录尚为空的首次样例元数据，后续命中绝不覆盖。"""
    captured = 0
    for observation in observations:
        source_path = str(observation.get("source_path") or "").strip()
        value = str(observation.get("parameter_value") or "").strip()
        if not source_path:
            continue
        try:
            source_key = normalize_full_path(source_path).casefold()
        except ValueError:
            continue
        member = db.query(SimilarityGroupMember).filter(
            SimilarityGroupMember.source_key == source_key,
            SimilarityGroupMember.status == ACTIVE,
        ).first()
        if not member:
            continue
        changed = False
        category = str(observation.get("first_category") or "").strip()
        if category and not str(member.first_category or "").strip():
            member.first_category = category
            changed = True
        if value and not str(member.first_parameter_value or "").strip():
            member.first_parameter_value = value
            changed = True
        if not str(member.first_sku or "").strip() and observation.get("first_sku"):
            member.first_sku = str(observation["first_sku"])
            changed = True
        candidate_source_file = str(observation.get("source_file") or "").strip()
        current_source_file = str(member.source_file or "").strip()
        if candidate_source_file:
            candidate_suffix = re.search(r"(\.[^.\\/]+)$", candidate_source_file)
            current_suffix = re.search(r"(\.[^.\\/]+)$", current_source_file)
            candidate_quality = (
                3 if candidate_suffix and candidate_suffix.group(1).casefold() in IMAGE_SOURCE_SUFFIXES
                else 2 if re.match(r"^(?:[a-zA-Z]:[\\/]|\\\\)", candidate_source_file)
                else 1
            )
            current_quality = (
                3 if current_suffix and current_suffix.group(1).casefold() in IMAGE_SOURCE_SUFFIXES
                else 2 if re.match(r"^(?:[a-zA-Z]:[\\/]|\\\\)", current_source_file)
                else 1 if current_source_file
                else 0
            )
            if not current_source_file or (
                observation.get("prefer_source_file") and candidate_quality > current_quality
            ):
                member.source_file = candidate_source_file
                changed = True
        if not str(member.source_task_id or "").strip() and observation.get("source_task_id"):
            member.source_task_id = str(observation["source_task_id"])
            changed = True
        if changed:
            captured += 1
    if captured:
        db.commit()
    return captured


def capture_first_category_rule_samples(
    db: Session,
    observations: Iterable[dict[str, Any]],
) -> int:
    """为小类规则补录首次样例；与全局成员一样只填空值、绝不覆盖。"""
    rows = list(observations)
    rules_by_source: dict[str, list[CategoryMappingRule]] = defaultdict(list)
    for rule in db.query(CategoryMappingRule).filter(
        CategoryMappingRule.status == ACTIVE,
    ).all():
        rules_by_source[rule.source_key].append(rule)
    if not rules_by_source:
        return 0

    from features.detail_catalog.detail_path_index_service import effective_category_map
    category_by_sku = effective_category_map(db)
    captured = 0
    for observation in rows:
        source_path = str(observation.get("source_path") or "").strip()
        value = str(observation.get("parameter_value") or "").strip()
        if not source_path:
            continue
        try:
            candidates = rules_by_source.get(normalize_full_path(source_path).casefold(), [])
        except ValueError:
            continue
        if not candidates:
            continue

        scope_data = observation.get("category_scope") or {}
        scope = (
            str(scope_data.get("major") or observation.get("major_category") or "").strip(),
            str(scope_data.get("minor") or observation.get("minor_category") or "").strip(),
        )
        sku = str(observation.get("first_sku") or "").strip()
        if not all(scope) and sku in category_by_sku:
            scope = category_by_sku[sku]
        if all(scope):
            candidates = [
                rule for rule in candidates
                if (rule.major_category, rule.minor_category) == scope
            ]
        else:
            category = str(observation.get("first_category") or "").strip()
            matching_minor = [rule for rule in candidates if rule.minor_category == category]
            if len({rule.major_category for rule in matching_minor}) == 1:
                candidates = matching_minor
            else:
                candidates = []

        for rule in candidates:
            changed = False
            if sku and not str(rule.first_sku or "").strip():
                rule.first_sku = sku
                changed = True
            if value and not str(rule.first_parameter_value or "").strip():
                rule.first_parameter_value = value
                changed = True
            source_file = str(observation.get("source_file") or "").strip()
            if source_file and not str(rule.source_file or "").strip():
                rule.source_file = source_file
                changed = True
            if not str(rule.source_task_id or "").strip() and observation.get("source_task_id"):
                rule.source_task_id = str(observation["source_task_id"])
                changed = True
            if int(rule.hit_count or 0) == 0:
                rule.hit_count = 1
                changed = True
            if changed:
                captured += 1
    if captured:
        db.commit()
    return captured


def _dice(left: set[str] | frozenset[str], right: set[str] | frozenset[str]) -> float:
    if not left and not right:
        return 1.0
    if not left or not right:
        return 0.0
    return 2 * len(left & right) / (len(left) + len(right))


def _jaccard(left: set[str] | frozenset[str], right: set[str] | frozenset[str]) -> float:
    if not left and not right:
        return 1.0
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


@lru_cache(maxsize=200_000)
def _similarity_parts(path: str) -> tuple[str, ...]:
    return tuple(parse_parameter_path(normalize_full_path(path)))


@lru_cache(maxsize=200_000)
def _level_similarity(source: str, candidate: str) -> tuple[float, float, float, float]:
    ngram = _dice(_ngrams(source), _ngrams(candidate))
    rapid = max(
        fuzz.ratio(_text(source), _text(candidate)),
        fuzz.token_ratio(" ".join(_tokens(source)), " ".join(_tokens(candidate))),
    ) / 100
    token = _jaccard(_tokens(source), _tokens(candidate))
    return ngram, rapid, token, 0.40 * ngram + 0.35 * rapid + 0.25 * token


def path_similarity(source_path: str, candidate_path: str) -> dict[str, Any]:
    source_parts = _similarity_parts(source_path)
    candidate_parts = _similarity_parts(candidate_path)
    levels: list[dict[str, float]] = []
    total = 0.0
    for weight, source, candidate in zip(LEVEL_WEIGHTS, source_parts, candidate_parts, strict=True):
        ngram, rapid, token, score = _level_similarity(source, candidate)
        levels.append({
            "ngram": round(ngram * 100, 2),
            "rapidfuzz": round(rapid * 100, 2),
            "token": round(token * 100, 2),
            "score": round(score * 100, 2),
        })
        total += weight * score
    return {"score": round(total * 100, 2), "levels": levels}


def suggest_groups(
    db: Session,
    source_path: str,
    *,
    exclude_group_id: str = "",
    limit: int = 5,
    include_all: bool = False,
    all_members: list[Any] | None = None,
) -> list[dict[str, Any]]:
    source_path = normalize_full_path(source_path)
    query_features = _features_for_path(source_path)
    feature_values = {feature for _, _, feature in query_features}
    candidate_member_ids: list[str] = []
    if feature_values and not include_all:
        candidate_member_ids = [row[0] for row in db.query(
            SimilarityFeature.member_id,
            func.count(SimilarityFeature.id).label("matches"),
        ).filter(
            SimilarityFeature.feature.in_(feature_values)
        ).group_by(SimilarityFeature.member_id).order_by(func.count(SimilarityFeature.id).desc()).limit(500)]

    members_query = db.query(SimilarityGroupMember).options(
        joinedload(SimilarityGroupMember.group)
    ).filter(SimilarityGroupMember.status == ACTIVE)
    candidate_members = (
        (all_members if all_members is not None else members_query.all())
        if include_all
        else members_query.filter(SimilarityGroupMember.id.in_(candidate_member_ids)).all()
        if candidate_member_ids else []
    )
    candidate_groups = {item.group_id for item in candidate_members if item.group_id != exclude_group_id}
    if not include_all and len(candidate_groups) < limit:
        all_members = members_query.all()
        member_by_id = {item.id: item for item in all_members}
        names = {item.id: parse_parameter_path(item.source_path)[-1] for item in all_members if item.group_id != exclude_group_id}
        for _, _, member_id in process.extract(
            parse_parameter_path(source_path)[-1], names, scorer=fuzz.ratio, limit=min(len(names), 1000)
        ):
            member = member_by_id.get(member_id)
            if member and member not in candidate_members:
                candidate_members.append(member)
        candidate_groups = {item.group_id for item in candidate_members if item.group_id != exclude_group_id}
        if len(candidate_groups) < limit:
            canonical_names = {
                item.id: parse_parameter_path(item.source_path)[-1]
                for item in all_members
                if item.is_canonical and item.group_id != exclude_group_id
            }
            for _, _, member_id in process.extract(
                parse_parameter_path(source_path)[-1],
                canonical_names,
                scorer=fuzz.ratio,
                limit=min(len(canonical_names), limit * 2),
            ):
                member = member_by_id.get(member_id)
                if member and member not in candidate_members:
                    candidate_members.append(member)

    best_by_group: dict[str, dict[str, Any]] = {}
    member_counts: dict[str, int] = defaultdict(int)
    for member in candidate_members:
        if member.group_id != exclude_group_id and member.group.status == ACTIVE:
            member_counts[member.group_id] += 1
    for member in candidate_members:
        if member.group_id == exclude_group_id or member.group.status != ACTIVE:
            continue
        scored = path_similarity(source_path, member.source_path)
        previous = best_by_group.get(member.group_id)
        if previous is None or scored["score"] > previous["score"]:
            best_by_group[member.group_id] = {
                "group_id": member.group_id,
                "target_path": member.group.target_path,
                "action": member.group.action or ACTION_MAP,
                "delete_reason": member.group.delete_reason or "",
                "recommendation_scope": {
                    "type": "persistent" if member.group.is_persistent else "global"
                },
                "matched_member_path": member.source_path,
                "member_count": member_counts[member.group_id],
                **scored,
            }
    suggestions = sorted(best_by_group.values(), key=lambda item: (-item["score"], item["target_path"]))
    return suggestions if include_all else suggestions[:limit]


def _validate_priorities(db: Session) -> None:
    groups = db.query(SimilarityGroup).options(joinedload(SimilarityGroup.members)).filter(
        SimilarityGroup.status == ACTIVE
    ).populate_existing().all()
    for group in groups:
        active = [item for item in group.members if item.status == ACTIVE]
        canonical = [item for item in active if item.is_canonical]
        if len(canonical) != 1 or canonical[0].source_key != group.target_key:
            raise ValueError(f"相似组 {group.target_path} 必须且只能有一个标准成员")
        priorities = [item.priority for item in active if item.priority is not None]
        if any(priority <= 0 for priority in priorities):
            raise ValueError("优先级必须为正整数")
        if len(priorities) != len(set(priorities)):
            raise ValueError(f"相似组 {group.target_path} 存在并列优先级")


def _revert_auto_major_split(db: Session, *, version: int) -> tuple[int, set[tuple[str, str]]]:
    """按原始版本记录撤销自动复制，保留此后人工修改过的规则。"""
    split = db.query(MappingVersion).filter_by(action="split_auto_major_rules").order_by(MappingVersion.version.desc()).first()
    if not split:
        return 0, set()
    changes = db.query(MappingVersionChange).filter_by(version=split.version, entity_type="category_rule").all()
    rules = {rule.id: rule for rule in db.query(CategoryMappingRule).filter_by(scope_level="minor", origin="migrated").all()}
    pending = []
    decision_fields = ("major_category", "minor_category", "scope_level", "origin", "source_key", "mode", "target_path", "target_key", "action", "priority", "status")
    for change in changes:
        after = json.loads(change.after_json)
        if after["scope_level"] != "minor" or after["origin"] != "migrated":
            continue
        rule = rules.get(change.entity_id)
        if rule is None or rule.status != ACTIVE:
            continue
        if any(getattr(rule, key) != after[key] for key in decision_fields):
            raise ValueError(f"自动复制规则 {rule.id} 已被修改，无法安全撤销")
        pending.append((rule, json.loads(change.before_json) if change.before_json else None))
    affected = {(rule.major_category, rule.minor_category) for rule, _ in pending}
    for rule, original in pending:
        before = _category_rule_json(rule)
        if original is None:
            db.delete(rule)
        else:
            for key, value in original.items():
                setattr(rule, key, value)
            rule.updated_at = datetime.now()
        _change(db, version, "category_rule", rule.id, before, original)
    return len(pending), affected


def _archive_auto_major_rules(db: Session, *, version: int) -> int:
    automatic = db.query(CategoryMappingRule).filter_by(scope_level="major", origin="auto", status=ACTIVE).all()
    for rule in automatic:
        before = _category_rule_json(rule)
        rule.status, rule.updated_at = ARCHIVED, datetime.now()
        _change(db, version, "category_rule", rule.id, before, _category_rule_json(rule))
    return len(automatic)


def ensure_auto_major_rules_retired(db: Session) -> dict[str, int]:
    """撤销历史自动复制，并归档仍生效的旧自动大类规则。"""
    split = db.query(MappingVersion).filter_by(action="split_auto_major_rules").first()
    reverted = db.query(MappingVersion).filter_by(action="revert_auto_major_split").first()
    active_auto = db.query(CategoryMappingRule.id).filter_by(scope_level="major", origin="auto", status=ACTIVE).first()
    if (not split or reverted) and not active_auto:
        return {"version": current_mapping_version(db), "changes": 0}
    version = _next_version(db, expected_version=current_mapping_version(db),
                            action="revert_auto_major_split", summary={"scope": "copied_minor_rules"})
    try:
        changed, scopes = _revert_auto_major_split(db, version=version) if not reverted else (0, set())
        changed += _archive_auto_major_rules(db, version=version)
        from features.detail_catalog.detail_path_index_service import invalidate_path_index
        if scopes or active_auto:
            invalidate_path_index(db, full=bool(active_auto), categories=scopes)
        db.commit()
    except Exception:
        db.rollback()
        raise
    if scopes or active_auto:
        from features.detail_catalog.detail_path_index_service import schedule_path_index_rebuild
        schedule_path_index_rebuild()
    return {"version": version, "changes": changed}


def ensure_major_rules_migrated(db: Session) -> dict[str, int]:
    """一次性补齐存量小类继承规则；不再生成大类规则。"""
    marker = db.query(MappingVersion).filter(MappingVersion.action == "backfill_major_rules").first()
    if marker:
        return {"version": marker.version, "changes": 0}
    version = _next_version(
        db, expected_version=current_mapping_version(db), action="backfill_major_rules",
        summary={"scope": "all_existing_minor_rules"},
    )
    try:
        from features.detail_catalog.detail_path_index_service import effective_category_map
        categories = effective_category_map(db)
        known = {
            (rule.major_category, rule.minor_category, rule.source_key)
            for rule in db.query(CategoryMappingRule).all()
        }
        globals_by_key = {
            member.source_key: member
            for member in db.query(SimilarityGroupMember).options(
                joinedload(SimilarityGroupMember.group)
            ).filter(SimilarityGroupMember.status == ACTIVE).all()
            if member.group.status == ACTIVE
        }
        changed = 0
        for sample in db.query(DetailSkuParameter).order_by(
            DetailSkuParameter.source_completed_at.desc(), DetailSkuParameter.position,
        ):
            scope = categories.get(sample.sku)
            if not scope:
                continue
            key = (*scope, sample.source_path.casefold())
            if key in known:
                continue
            known.add(key)
            member = globals_by_key.get(key[2])
            rule = CategoryMappingRule(
                major_category=scope[0], minor_category=scope[1],
                scope_level="minor", origin="manual",
                source_path=sample.source_path, source_key=key[2], mode="inherit",
                target_path=member.group.target_path if member else sample.source_path,
                target_key=member.group.target_key if member else key[2],
                action=(member.group.action or ACTION_MAP) if member else ACTION_MAP,
                status=ACTIVE, first_sku=sample.sku, hit_count=1,
                source_file=sample.source_file or "",
                first_parameter_value=sample.parameter_value or "",
            )
            db.add(rule)
            db.flush()
            _change(db, version, "category_rule", rule.id, None, _category_rule_json(rule))
            changed += 1
        db.commit()
        return {"version": version, "changes": changed}
    except Exception:
        db.rollback()
        raise


def commit_changes(
    db: Session,
    *,
    expected_version: int,
    changes: list[dict[str, Any]],
    source_task_id: str = "",
    source_file: str = "",
    action: str = "manual_commit",
    dry_run: bool = False,
    source_ip: str = "",
    commit: bool = True,
) -> dict[str, Any]:
    """原子应用前端/任务人工变更；自动流程不得调用 priority 变更。"""
    if not changes:
        actual = current_mapping_version(db)
        if actual != int(expected_version):
            raise MappingVersionConflict(
                f"全局映射版本已从 {expected_version} 更新为 {actual}，请刷新后重试"
            )
        return {"version": actual, "changes": 0}

    from features.detail_catalog.detail_path_index_service import active_mapping_map
    mapping_before = active_mapping_map(db)
    preview_before = runtime_mapping_snapshot(db) if dry_run else None
    version = _next_version(
        db,
        expected_version=expected_version,
        action=action,
        summary={"changes": len(changes), "source_ip": source_ip},
        source_task_id=source_task_id,
        source_file=source_file,
    )
    touched_members: set[str] = set()
    try:
        # Check before applying any unlock: unlock and edits must be separate approvals.
        for item in changes:
            operation = item.get("operation")
            if operation == "set_group_locked":
                if len(changes) != 1 or type(item.get("is_locked")) is not bool:
                    raise ValueError("固定或解除固定必须单独提交，并指定布尔状态")
                continue
            if operation == "set_priorities":
                continue
            if operation in {"set_category_rule", "reset_auto_major_rule"}:
                source_key = normalize_full_path(item.get("source_path")).casefold()
                locked_source = db.query(SimilarityGroupMember).join(SimilarityGroup).filter(
                    SimilarityGroupMember.source_key == source_key,
                    SimilarityGroupMember.status == ACTIVE,
                    SimilarityGroup.is_locked.is_(True),
                ).first()
                if locked_source:
                    raise ValueError("人工固定规则需先单独解除固定，才能更改分类例外")
                continue
            ids = {str(item.get(key) or "") for key in ("group_id", "source_group_id", "target_group_id")}
            member = db.get(SimilarityGroupMember, str(item.get("member_id") or ""))
            if member:
                ids.add(member.group_id)
            if operation == "reassign_member":
                target = db.query(SimilarityGroup).filter_by(target_key=normalize_full_path(item.get("target_path")).casefold()).first()
                if target:
                    ids.add(target.id)
            if any(group.is_locked for group in db.query(SimilarityGroup).filter(SimilarityGroup.id.in_(ids)).all()):
                raise ValueError("人工固定规则需先单独解除固定，才能更改目标、动作或适用范围")
        for item in changes:
            operation = str(item.get("operation") or "")
            if operation == "set_category_rule":
                major, minor = str(item.get("major") or "").strip(), str(item.get("minor") or "").strip()
                scope_level = str(item.get("scope_level") or "minor")
                if scope_level not in {"major", "minor"} or not major or (scope_level == "minor" and not minor):
                    raise ValueError("大类规则必须指定大类，小类规则必须同时指定大类和小类")
                if scope_level == "major":
                    minor = ""
                source = normalize_full_path(item.get("source_path"))
                mode, rule_action = item.get("mode", "override"), item.get("action", ACTION_MAP)
                if mode not in {"inherit", "override", "disabled"} or rule_action not in {ACTION_MAP, ACTION_DELETE}:
                    raise ValueError("小类规则模式或动作无效")
                if mode == "override" and rule_action == ACTION_MAP and not str(item.get("target_path") or "").strip():
                    raise ValueError(f"小类映射目标不能为空：{source}")
                target = normalize_full_path(item.get("target_path") or source)
                priority = item.get("priority")
                if priority is not None and (type(priority) is not int or priority <= 0):
                    raise ValueError("优先级必须为正整数")
                rule = db.query(CategoryMappingRule).filter_by(major_category=major, minor_category=minor, source_key=source.casefold()).first()
                before = _category_rule_json(rule) if rule else None
                if not rule:
                    rule = CategoryMappingRule(major_category=major, minor_category=minor, source_path=source, source_key=source.casefold())
                    db.add(rule)
                rule.mode, rule.action, rule.target_path, rule.target_key = mode, rule_action, target, target.casefold()
                rule.scope_level = scope_level
                # 显式提交的大类和小类规则都属于人工决定；旧自动规则仅允许从历史快照读取。
                rule.origin = "manual"
                rule.priority = priority if mode == "override" and rule_action == ACTION_MAP else None
                rule.source_task_id = source_task_id or rule.source_task_id
                for field in ("first_sku", "source_file", "first_parameter_value"):
                    value = str(item.get(field) or "").strip()
                    if value and not str(getattr(rule, field) or "").strip():
                        setattr(rule, field, value)
                if int(rule.hit_count or 0) == 0:
                    raw_hit_count = item.get("hit_count")
                    if type(raw_hit_count) is int and raw_hit_count > 0:
                        rule.hit_count = raw_hit_count
                    elif any(
                        str(item.get(field) or "").strip()
                        for field in ("first_sku", "source_file", "first_parameter_value")
                    ):
                        rule.hit_count = 1
                rule.status, rule.updated_at = ACTIVE, datetime.now()
                db.flush()
                _change(db, version, "category_rule", rule.id, before, _category_rule_json(rule))
            elif operation == "reset_auto_major_rule":
                major = str(item.get("major") or "").strip()
                source = normalize_full_path(item.get("source_path"))
                rule = db.query(CategoryMappingRule).filter_by(
                    major_category=major, minor_category="", scope_level="major",
                    source_key=source.casefold(),
                ).first()
                if rule:
                    before = _category_rule_json(rule)
                    rule.status, rule.updated_at = ARCHIVED, datetime.now()
                    _change(db, version, "category_rule", rule.id, before, _category_rule_json(rule))
            elif operation == "create_group":
                target = normalize_full_path(item.get("target_path"))
                group_action = str(item.get("action") or ACTION_MAP)
                if group_action not in {ACTION_MAP, ACTION_DELETE}:
                    raise ValueError("相似组动作只支持映射或删除")
                if db.query(SimilarityGroup).filter(SimilarityGroup.target_key == target.casefold()).first():
                    raise ValueError(f"统一目标已经存在：{target}")
                group = SimilarityGroup(
                    id=str(item.get("group_id") or uuid.uuid4()),
                    target_path=target,
                    target_key=target.casefold(),
                    action=group_action,
                    is_persistent=bool(item.get("is_persistent")),
                    delete_reason=str(item.get("delete_reason") or ""),
                    status=ACTIVE,
                    note=str(item.get("note") or ""),
                )
                db.add(group)
                db.flush()
                _change(db, version, "group", group.id, None, _group_json(group))
                canonical = _ensure_canonical(db, group)
                _change(db, version, "member", canonical.id, None, _member_json(canonical))
                touched_members.add(canonical.id)
                for raw in item.get("members") or []:
                    source = normalize_full_path(raw.get("source_path"))
                    member, before = _assign_member(
                        db,
                        group=group,
                        source_path=source,
                        source_task_id=source_task_id,
                        values=raw,
                    )
                    _change(db, version, "member", member.id, before, _member_json(member))
                    touched_members.add(member.id)
            elif operation == "move_member":
                member = db.get(SimilarityGroupMember, str(item.get("member_id") or ""))
                target_group = db.get(SimilarityGroup, str(item.get("target_group_id") or ""))
                if not member or not target_group or target_group.status != ACTIVE:
                    raise ValueError("待移动成员或目标相似组不存在")
                if member.is_canonical:
                    raise ValueError("标准成员不能移出，请更改统一目标")
                before = _member_json(member)
                member.group_id = target_group.id
                member.priority = None
                member.updated_at = datetime.now()
                db.flush()
                _change(db, version, "member", member.id, before, _member_json(member))
                touched_members.add(member.id)
            elif operation == "add_member":
                group = db.get(SimilarityGroup, str(item.get("group_id") or ""))
                source = normalize_full_path(item.get("source_path"))
                if not group or group.status != ACTIVE:
                    raise ValueError("目标相似组不存在")
                member, before = _assign_member(
                    db,
                    group=group,
                    source_path=source,
                    source_task_id=source_task_id,
                    values=item,
                )
                _change(db, version, "member", member.id, before, _member_json(member))
                touched_members.add(member.id)
            elif operation == "reassign_member":
                member = db.get(SimilarityGroupMember, str(item.get("member_id") or ""))
                if not member:
                    raise ValueError("待更换目标的成员不存在")
                if member.is_canonical and member.status == ACTIVE:
                    raise ValueError("标准成员不能更换目标，请修改整个相似组的统一目标")
                target = normalize_full_path(item.get("target_path"))
                group_action = str(item.get("action") or ACTION_MAP)
                if group_action not in {ACTION_MAP, ACTION_DELETE}:
                    raise ValueError("相似组动作只支持映射或删除")
                group = db.query(SimilarityGroup).filter(
                    SimilarityGroup.target_key == target.casefold(),
                    SimilarityGroup.status == ACTIVE,
                ).first()
                if group and (group.action or ACTION_MAP) != group_action:
                    raise ValueError(
                        f"统一目标当前是{'删除' if group.action == ACTION_DELETE else '映射'}组"
                    )
                if group and "is_persistent" in item and group.is_persistent != bool(item["is_persistent"]):
                    raise ValueError("统一目标属于另一规则范围，请切换对应页签操作")
                if group is None:
                    group = SimilarityGroup(
                        target_path=target,
                        target_key=target.casefold(),
                        action=group_action,
                        is_persistent=bool(item.get("is_persistent")),
                        delete_reason=(
                            str(item.get("delete_reason") or "")
                            if group_action == ACTION_DELETE else None
                        ),
                        status=ACTIVE,
                        note=str(item.get("note") or ""),
                    )
                    db.add(group)
                    db.flush()
                    _change(db, version, "group", group.id, None, _group_json(group))
                    if member.source_key != group.target_key:
                        canonical = _ensure_canonical(db, group)
                        _change(db, version, "member", canonical.id, None, _member_json(canonical))
                        touched_members.add(canonical.id)
                assigned, before = _assign_member(
                    db,
                    group=group,
                    source_path=member.source_path,
                    source_task_id=source_task_id,
                    values=item,
                    member=member,
                )
                _change(db, version, "member", assigned.id, before, _member_json(assigned))
                touched_members.add(assigned.id)
            elif operation == "set_priorities":
                group = db.get(SimilarityGroup, str(item.get("group_id") or ""))
                if not group:
                    raise ValueError("相似组不存在")
                if (group.action or ACTION_MAP) == ACTION_DELETE:
                    raise ValueError("删除组不使用优先级")
                priorities = {str(key): value for key, value in (item.get("priorities") or {}).items()}
                priorities_by_source = item.get("priorities_by_source") or {}
                members = db.query(SimilarityGroupMember).filter(
                    SimilarityGroupMember.group_id == group.id,
                    SimilarityGroupMember.status == ACTIVE,
                ).all()
                for member in members:
                    if member.is_canonical:
                        continue
                    if member.source_key in priorities_by_source:
                        priorities[member.id] = priorities_by_source[member.source_key]
                    if member.id not in priorities:
                        continue
                    before = _member_json(member)
                    value = priorities.get(member.id)
                    member.priority = int(value) if value not in (None, "") else None
                    _change(db, version, "member", member.id, before, _member_json(member))
                    touched_members.add(member.id)
            elif operation == "set_group_action":
                group = db.get(SimilarityGroup, str(item.get("group_id") or ""))
                if not group or group.status != ACTIVE:
                    raise ValueError("相似组不存在")
                group_action = str(item.get("action") or "")
                if group_action not in {ACTION_MAP, ACTION_DELETE}:
                    raise ValueError("相似组动作只支持映射或删除")
                before_group = _group_json(group)
                group.action = group_action
                group.delete_reason = str(item.get("delete_reason") or "") if group_action == ACTION_DELETE else None
                group.updated_at = datetime.now()
                _change(db, version, "group", group.id, before_group, _group_json(group))
                if group_action == ACTION_DELETE:
                    for member in group.members:
                        if member.status != ACTIVE or member.is_canonical or member.priority is None:
                            continue
                        before_member = _member_json(member)
                        member.priority = None
                        _change(db, version, "member", member.id, before_member, _member_json(member))
                        touched_members.add(member.id)
            elif operation == "set_group_locked":
                group = db.get(SimilarityGroup, str(item.get("group_id") or ""))
                if not group or group.status != ACTIVE:
                    raise ValueError("相似组不存在")
                before_group = _group_json(group)
                group.is_locked = item["is_locked"]
                group.updated_at = datetime.now()
                _change(db, version, "group", group.id, before_group, _group_json(group))
            elif operation == "set_group_persistent":
                group = db.get(SimilarityGroup, str(item.get("group_id") or ""))
                if not group or group.status != ACTIVE:
                    raise ValueError("相似组不存在")
                before_group = _group_json(group)
                group.is_persistent = bool(item.get("is_persistent"))
                group.updated_at = datetime.now()
                _change(db, version, "group", group.id, before_group, _group_json(group))
            elif operation == "change_target":
                group = db.get(SimilarityGroup, str(item.get("group_id") or ""))
                if not group:
                    raise ValueError("相似组不存在")
                target = normalize_full_path(item.get("target_path"))
                collision = db.query(SimilarityGroup).filter(
                    SimilarityGroup.target_key == target.casefold(),
                    SimilarityGroup.id != group.id,
                    SimilarityGroup.status == ACTIVE,
                ).first()
                if collision:
                    raise ValueError(f"目标已属于相似组 {collision.id}，请先执行合并预览")
                before_group = _group_json(group)
                target_member = db.query(SimilarityGroupMember).filter(
                    SimilarityGroupMember.source_key == target.casefold(),
                    SimilarityGroupMember.status == ACTIVE,
                ).first()
                target_member_before = _member_json(target_member) if target_member else None
                old_canonical = next((m for m in group.members if m.is_canonical and m.status == ACTIVE), None)
                if old_canonical:
                    before_member = _member_json(old_canonical)
                    old_canonical.is_canonical = False
                    old_canonical.priority = None
                    _change(db, version, "member", old_canonical.id, before_member, _member_json(old_canonical))
                    touched_members.add(old_canonical.id)
                group.target_path = target
                group.target_key = target.casefold()
                group.updated_at = datetime.now()
                db.flush()
                _change(db, version, "group", group.id, before_group, _group_json(group))
                canonical = _ensure_canonical(db, group)
                touched_members.add(canonical.id)
                if not old_canonical or canonical.id != old_canonical.id:
                    _change(
                        db,
                        version,
                        "member",
                        canonical.id,
                        target_member_before,
                        _member_json(canonical),
                    )
            elif operation == "merge_groups":
                source_group = db.get(SimilarityGroup, str(item.get("source_group_id") or ""))
                target_group = db.get(SimilarityGroup, str(item.get("target_group_id") or ""))
                if not source_group or not target_group or source_group.id == target_group.id:
                    raise ValueError("待合并相似组无效")
                if (source_group.action or ACTION_MAP) != (target_group.action or ACTION_MAP):
                    raise ValueError("映射组与删除组不能直接合并")
                for member in list(source_group.members):
                    before = _member_json(member)
                    if member.is_canonical:
                        member.is_canonical = False
                    member.group_id = target_group.id
                    member.priority = None
                    _change(db, version, "member", member.id, before, _member_json(member))
                    touched_members.add(member.id)
                for member in target_group.members:
                    if not member.is_canonical:
                        before = _member_json(member)
                        member.priority = None
                        _change(db, version, "member", member.id, before, _member_json(member))
                before_group = _group_json(source_group)
                source_group.status = ARCHIVED
                _change(db, version, "group", source_group.id, before_group, _group_json(source_group))
                _ensure_canonical(db, target_group)
            elif operation == "archive_group":
                group = db.get(SimilarityGroup, str(item.get("group_id") or ""))
                if not group:
                    raise ValueError("相似组不存在")
                before_group = _group_json(group)
                group.status = ARCHIVED
                _change(db, version, "group", group.id, before_group, _group_json(group))
                for member in group.members:
                    before = _member_json(member)
                    member.status = ARCHIVED
                    _change(db, version, "member", member.id, before, _member_json(member))
                    touched_members.add(member.id)
            elif operation == "restore_group":
                group = db.get(SimilarityGroup, str(item.get("group_id") or ""))
                if not group or group.status != ARCHIVED:
                    raise ValueError("待恢复的归档相似组不存在")

                archived_members = [member for member in group.members if member.status == ARCHIVED]
                source_keys = [member.source_key for member in archived_members]
                if len(source_keys) != len(set(source_keys)):
                    raise ValueError("归档相似组包含重复成员，无法安全恢复")
                conflict = None
                if source_keys:
                    conflict = db.query(SimilarityGroupMember).filter(
                        SimilarityGroupMember.source_key.in_(source_keys),
                        SimilarityGroupMember.status == ACTIVE,
                    ).first()
                if conflict:
                    raise ValueError(
                        f"归档成员已经属于其他活跃相似组，无法恢复：{conflict.source_path}"
                    )

                before_group = _group_json(group)
                group.status = ACTIVE
                group.updated_at = datetime.now()
                _change(db, version, "group", group.id, before_group, _group_json(group))
                for member in archived_members:
                    before_member = _member_json(member)
                    member.status = ACTIVE
                    member.updated_at = datetime.now()
                    _change(db, version, "member", member.id, before_member, _member_json(member))
                    touched_members.add(member.id)

                # SessionLocal 关闭了 autoflush；标准成员查询前必须先让恢复状态对当前事务可见。
                db.flush()
                canonical_before = next(
                    (member for member in group.members if member.source_key == group.target_key),
                    None,
                )
                canonical_before_json = _member_json(canonical_before) if canonical_before else None
                canonical = _ensure_canonical(db, group)
                canonical_after_json = _member_json(canonical)
                if canonical_before_json != canonical_after_json:
                    _change(
                        db,
                        version,
                        "member",
                        canonical.id,
                        canonical_before_json,
                        canonical_after_json,
                    )
                touched_members.add(canonical.id)
            elif operation == "reuse_archived_group":
                group = db.get(SimilarityGroup, str(item.get("group_id") or ""))
                if not group or group.status != ARCHIVED:
                    raise ValueError("待重新启用的归档相似组不存在")
                group_action = str(item.get("action") or ACTION_MAP)
                if group_action not in {ACTION_MAP, ACTION_DELETE}:
                    raise ValueError("相似组动作只支持映射或删除")
                before_group = _group_json(group)
                group.status = ACTIVE
                group.action = group_action
                group.delete_reason = (
                    str(item.get("delete_reason") or "") if group_action == ACTION_DELETE else None
                )
                group.updated_at = datetime.now()
                db.flush()
                _change(db, version, "group", group.id, before_group, _group_json(group))
                canonical = _ensure_canonical(db, group)
                _change(db, version, "member", canonical.id, None, _member_json(canonical))
                touched_members.add(canonical.id)
            elif operation == "archive_member":
                member = db.get(SimilarityGroupMember, str(item.get("member_id") or ""))
                if not member:
                    raise ValueError("组成员不存在")
                if member.is_canonical:
                    raise ValueError("标准成员不能单独归档")
                before = _member_json(member)
                member.status = ARCHIVED
                member.priority = None
                _change(db, version, "member", member.id, before, _member_json(member))
                touched_members.add(member.id)
            else:
                raise ValueError(f"不支持的相似组操作：{operation}")

        db.flush()
        scoped_ranks: dict[tuple[str, str, str], set[int]] = defaultdict(set)
        for rule in db.query(CategoryMappingRule).filter_by(status=ACTIVE, mode="override", action=ACTION_MAP).all():
            if rule.priority is None or rule.source_key == rule.target_key:
                continue
            key = (rule.major_category, rule.minor_category, rule.target_key)
            if rule.priority in scoped_ranks[key]:
                raise ValueError(f"分类组优先级不可并列：{rule.major_category} / {rule.minor_category} / {rule.target_path}")
            scoped_ranks[key].add(rule.priority)
        for major, minor in {(str(item.get("major")), str(item.get("minor"))) for item in changes if item.get("operation") == "set_category_rule"}:
            effective = {member.source_key: (member.group.target_key, member.priority) for member in db.query(SimilarityGroupMember).options(joinedload(SimilarityGroupMember.group)).filter_by(status=ACTIVE).all() if member.group.status == ACTIVE and member.group.action == ACTION_MAP}
            for rule in db.query(CategoryMappingRule).filter_by(major_category=major, minor_category=minor, status=ACTIVE).all():
                if rule.mode == "inherit":
                    continue
                effective.pop(rule.source_key, None)
                if rule.mode == "override" and rule.action == ACTION_MAP:
                    effective[rule.source_key] = (rule.target_key, rule.priority)
            ranks: dict[str, set[int]] = defaultdict(set)
            for source, (target, priority) in effective.items():
                if priority is None or source == target:
                    continue
                if priority in ranks[target]:
                    raise ValueError(f"分类生效组的优先级与其他来源并列：{major} / {minor} / {target}")
                ranks[target].add(priority)
        _validate_priorities(db)
        for member_id in touched_members:
            member = db.get(SimilarityGroupMember, member_id)
            if member:
                rebuild_member_features(db, member)
        from features.detail_catalog.detail_path_index_service import invalidate_path_index_for_mapping_diff
        path_index_invalidated = invalidate_path_index_for_mapping_diff(
            db, mapping_before, active_mapping_map(db)
        )
        category_scopes: set[tuple[str, str]] = set()
        changed_major_categories: set[str] = set()
        for item in changes:
            if item.get("operation") != "set_category_rule":
                continue
            major = str(item.get("major") or "")
            if str(item.get("scope_level") or "minor") == "major":
                changed_major_categories.add(major)
            else:
                category_scopes.add((major, str(item.get("minor") or "")))
        if changed_major_categories:
            from features.detail_catalog.detail_path_index_service import effective_category_map
            affected = effective_category_map(db).values()
            category_scopes.update(scope for scope in affected if scope[0] in changed_major_categories)
        if category_scopes:
            from features.detail_catalog.detail_path_index_service import invalidate_path_index
            invalidate_path_index(db, categories=category_scopes)
            path_index_invalidated = True
        preview_after = runtime_mapping_snapshot(db) if dry_run else None
        if dry_run:
            db.rollback()
        elif commit:
            db.commit()
    except Exception:
        db.rollback()
        raise
    if path_index_invalidated and not dry_run and commit:
        from features.detail_catalog.detail_path_index_service import schedule_path_index_rebuild
        schedule_path_index_rebuild()
    result = {"version": version, "changes": len(changes)}
    if dry_run:
        result["before"] = preview_before
        result["after"] = preview_after
    return result


def _category_rule_json(rule: CategoryMappingRule) -> dict[str, Any]:
    return {key: getattr(rule, key) for key in (
        "id", "major_category", "minor_category", "scope_level", "origin", "source_path", "source_key", "mode",
        "target_path", "target_key", "action", "priority", "status", "source_task_id",
        "first_sku", "hit_count", "source_file", "first_parameter_value",
    )}


def _current_snapshot(db: Session) -> dict[str, dict[str, dict[str, Any]]]:
    return {
        "category_transform": {item.id: _transform_json(item) for item in db.query(CategoryParameterTransformRule).all()},
        "category_rule": {item.id: _category_rule_json(item) for item in db.query(CategoryMappingRule).all()},
        "group": {item.id: _group_json(item) for item in db.query(SimilarityGroup).all()},
        "member": {item.id: _member_json(item) for item in db.query(SimilarityGroupMember).all()},
    }


def _transform_json(row):
    return {key: getattr(row, key) for key in ("id", "major_category", "minor_category", "source_path", "source_key", "config_json", "version", "source_task_id")}


def snapshot_at_version(db: Session, version: int) -> dict[str, dict[str, dict[str, Any]]]:
    current = current_mapping_version(db)
    if version < 1 or version > current:
        raise ValueError("映射版本不存在")
    snapshot = _current_snapshot(db)
    changes = db.query(MappingVersionChange).filter(
        MappingVersionChange.version > version
    ).order_by(MappingVersionChange.version.desc(), MappingVersionChange.created_at.desc()).all()
    for change in changes:
        entities = snapshot[change.entity_type]
        if change.before_json is None:
            entities.pop(change.entity_id, None)
        else:
            entities[change.entity_id] = json.loads(change.before_json)
    return snapshot


def version_diff(db: Session, version: int) -> dict[str, Any]:
    target = snapshot_at_version(db, version)
    current = _current_snapshot(db)
    result: dict[str, Any] = {"target_version": version, "current_version": current_mapping_version(db)}
    for entity_type in ("group", "member", "category_rule", "category_transform"):
        current_rows = current[entity_type]
        target_rows = target[entity_type]
        result[entity_type] = {
            "created": sum(key not in current_rows for key in target_rows),
            "updated": sum(key in current_rows and current_rows[key] != value for key, value in target_rows.items()),
            "archived": sum(key not in target_rows for key in current_rows),
        }
    return result


def restore_version(db: Session, *, target_version: int, expected_version: int) -> dict[str, Any]:
    from features.detail_catalog.detail_path_index_service import active_mapping_map
    mapping_before = active_mapping_map(db)
    target = snapshot_at_version(db, target_version)
    current = _current_snapshot(db)
    locked_keys: set[str] = set()
    for group_id, group in current["group"].items():
        if not group.get("is_locked"):
            continue
        restored = target["group"].get(group_id)
        fields = ("target_path", "action", "is_persistent", "status")
        current_members = {row["id"]: (row["source_path"], row["status"]) for row in current["member"].values() if row["group_id"] == group_id}
        target_members = {row["id"]: (row["source_path"], row["status"]) for row in target["member"].values() if row["group_id"] == group_id}
        if not restored or any(restored.get(key) != group.get(key) for key in fields) or current_members != target_members:
            raise ValueError("人工固定规则需先单独解除固定，才能恢复会改变目标或适用范围的历史版本")
        # 旧快照没有固定标记；恢复历史不能隐式解除人工固定。
        restored["is_locked"] = True
        locked_keys.update(row["source_key"] for row in current["member"].values() if row["group_id"] == group_id and row["status"] == ACTIVE)
    rule_fields = ("major_category", "minor_category", "scope_level", "source_key", "mode", "target_path", "action", "status")
    def protected_rules(rows):
        return {key: tuple(row.get(field, "minor" if field == "scope_level" else None) for field in rule_fields) for key, row in rows.items() if row["source_key"] in locked_keys}
    if protected_rules(current["category_rule"]) != protected_rules(target["category_rule"]):
        raise ValueError("人工固定规则需先单独解除固定，才能恢复会改变分类例外的历史版本")
    def protected_transforms(rows):
        return {key: row for key, row in rows.items() if row["source_key"] in locked_keys}
    if protected_transforms(current["category_transform"]) != protected_transforms(target["category_transform"]):
        raise ValueError("人工固定规则需先单独解除固定，才能恢复会改变参数转换的历史版本")
    changes: list[tuple[str, str, dict[str, Any] | None, dict[str, Any] | None]] = []
    for entity_type in ("group", "member", "category_rule", "category_transform"):
        keys = set(current[entity_type]) | set(target[entity_type])
        for key in keys:
            if current[entity_type].get(key) != target[entity_type].get(key):
                changes.append((entity_type, key, current[entity_type].get(key), target[entity_type].get(key)))
    version = _next_version(
        db,
        expected_version=expected_version,
        action="restore_version",
        summary={"target_version": target_version, "changes": len(changes)},
    )
    try:
        observed_samples = {
            member.id: {
                "first_sku": member.first_sku,
                "source_file": member.source_file,
                "first_parameter_value": member.first_parameter_value,
            }
            for member in db.query(SimilarityGroupMember).all()
        }
        # 成员先归档，再恢复组，避免唯一键/外键在中间态冲突。
        for member in db.query(SimilarityGroupMember).all():
            member.status = ARCHIVED
            member.is_canonical = False
            member.priority = None
        for group in db.query(SimilarityGroup).all():
            group.status = ARCHIVED
        db.flush()
        for member in db.query(SimilarityGroupMember).all():
            if member.id not in target["member"]:
                db.delete(member)
        db.flush()
        for group in db.query(SimilarityGroup).all():
            if group.id not in target["group"]:
                db.delete(group)
        db.flush()
        for payload in target["group"].values():
            group = db.get(SimilarityGroup, payload["id"]) or SimilarityGroup(id=payload["id"])
            for key in ("target_path", "target_key", "action", "is_persistent", "is_locked", "delete_reason", "status", "note"):
                if key == "action":
                    setattr(group, key, payload.get(key) or ACTION_MAP)
                elif key in {"is_persistent", "is_locked"}:
                    setattr(group, key, bool(payload.get(key, False)))
                else:
                    setattr(group, key, payload.get(key))
            db.add(group)
        db.flush()
        for payload in target["member"].values():
            member = db.get(SimilarityGroupMember, payload["id"]) or SimilarityGroupMember(id=payload["id"])
            observed = observed_samples.get(payload["id"], {})
            for key in (
                "group_id", "source_path", "source_key", "priority", "is_canonical", "status",
                "source_task_id", "first_category", "first_sku", "hit_count", "source_file", "note",
                "first_parameter_value",
            ):
                value = payload.get(key)
                if key in {"first_sku", "source_file", "first_parameter_value"} and observed.get(key):
                    value = observed[key]
                setattr(member, key, value)
            db.add(member)
            db.flush()
            rebuild_member_features(db, member)
        for rule in db.query(CategoryMappingRule).all():
            if rule.id not in target["category_rule"]:
                db.delete(rule)
        db.flush()
        for payload in target["category_rule"].values():
            rule = db.get(CategoryMappingRule, payload["id"]) or CategoryMappingRule(id=payload["id"])
            restored = {"scope_level": "minor", "origin": "manual", **payload}
            for key in (
                "id", "major_category", "minor_category", "scope_level", "origin",
                "source_path", "source_key", "mode", "target_path", "target_key",
                "action", "priority", "status", "source_task_id", "first_sku",
                "hit_count", "source_file", "first_parameter_value",
            ):
                setattr(rule, key, restored.get(key))
            rule.updated_at = datetime.now()
            db.add(rule)
        db.flush()
        for transform in db.query(CategoryParameterTransformRule).all():
            if transform.id not in target["category_transform"]:
                db.delete(transform)
        db.flush()
        for payload in target["category_transform"].values():
            transform = db.get(CategoryParameterTransformRule, payload["id"]) or CategoryParameterTransformRule(id=payload["id"])
            for key, value in payload.items():
                setattr(transform, key, value)
            db.add(transform)
        db.flush()
        for entity_type, entity_id, before, after in changes:
            _change(db, version, entity_type, entity_id, before, after)
        split_changes, _ = _revert_auto_major_split(db, version=version)
        split_changes += _archive_auto_major_rules(db, version=version)
        _validate_priorities(db)
        from features.detail_catalog.detail_path_index_service import invalidate_path_index_for_mapping_diff
        path_index_invalidated = invalidate_path_index_for_mapping_diff(
            db, mapping_before, active_mapping_map(db)
        )
        category_scopes = {(row["major_category"], row["minor_category"]) for rows in (current["category_rule"], target["category_rule"]) for row in rows.values()}
        if category_scopes:
            from features.detail_catalog.detail_path_index_service import invalidate_path_index
            invalidate_path_index(db, full=True)
            path_index_invalidated = True
        db.commit()
    except Exception:
        db.rollback()
        raise
    if path_index_invalidated:
        from features.detail_catalog.detail_path_index_service import schedule_path_index_rebuild
        schedule_path_index_rebuild()
    return {"version": version, "restored_from": target_version, "changes": len(changes) + split_changes}


def list_versions(db: Session, limit: int = 100) -> list[dict[str, Any]]:
    return [{
        "version": item.version,
        "action": item.action,
        "summary": json.loads(item.summary_json or "{}"),
        "source_task_id": item.source_task_id or "",
        "source_file": item.source_file or "",
        "created_at": item.created_at.isoformat() if item.created_at else "",
    } for item in db.query(MappingVersion).order_by(MappingVersion.version.desc()).limit(limit)]


def submitted_path_history(
    db: Session, source_path: str, limit: int = 30, major: str = "", minor: str = "",
) -> list[dict[str, Any]]:
    """列出原路径曾提交的映射，供任务审核只恢复这一条草稿。"""
    source = normalize_full_path(source_path)
    source_key = source.casefold()
    path_query = (
        db.query(MappingVersionChange, MappingVersion)
        .join(MappingVersion, MappingVersion.version == MappingVersionChange.version)
        .filter(MappingVersionChange.entity_type.in_(("member", "category_rule")))
        .filter(func.json_extract(MappingVersionChange.after_json, "$.source_key") == source_key)
    )
    if major:
        category_match = and_(
            MappingVersionChange.entity_type == "category_rule",
            func.json_extract(MappingVersionChange.after_json, "$.major_category") == major,
            or_(
                func.json_extract(MappingVersionChange.after_json, "$.scope_level") == "major",
                func.json_extract(MappingVersionChange.after_json, "$.minor_category") == minor,
            ),
        )
        path_query = path_query.filter(or_(MappingVersionChange.entity_type == "member", category_match))
    path_changes = (
        path_query
        .order_by(MappingVersionChange.version.desc(), MappingVersionChange.created_at.desc())
        .limit(max(limit * 8, 100))
        .all()
    )
    group_ids = {
        str(row.get("group_id"))
        for change, _ in path_changes if change.entity_type == "member"
        for row in (json.loads(change.after_json or "null"), json.loads(change.before_json or "null"))
        if row and row.get("group_id")
    }
    group_changes = (
        db.query(MappingVersionChange, MappingVersion)
        .join(MappingVersion, MappingVersion.version == MappingVersionChange.version)
        .filter(MappingVersionChange.entity_type == "group", MappingVersionChange.entity_id.in_(group_ids))
        .all()
    ) if group_ids else []
    changes = sorted([*path_changes, *group_changes], key=lambda pair: pair[0].version, reverse=True)
    result: list[dict[str, Any]] = []
    seen: set[tuple[int, str, str, str, str]] = set()
    snapshots: dict[int, dict[str, dict[str, dict[str, Any]]]] = {}
    for change, version in changes:
        row = json.loads(change.after_json or "null")
        if not row or row.get("status") != ACTIVE:
            continue
        category_scope = None
        if change.entity_type in {"member", "group"}:
            if version.version not in snapshots:
                snapshots[version.version] = snapshot_at_version(db, version.version)
            snapshot = snapshots[version.version]
            if change.entity_type == "group":
                group = row
                row = next((member for member in snapshot["member"].values()
                            if member.get("group_id") == group.get("id")
                            and member.get("source_key") == source_key
                            and member.get("status") == ACTIVE), None)
                if not row:
                    continue
            else:
                group = snapshot["group"].get(row.get("group_id"))
            if not group or group.get("status") != ACTIVE or group.get("action", ACTION_MAP) != ACTION_MAP:
                continue
            scope = "persistent" if group.get("is_persistent") else "global"
            target = group.get("target_path") or ""
        else:
            if row.get("mode") != "override" or row.get("action", ACTION_MAP) != ACTION_MAP:
                continue
            scope = "major" if row.get("scope_level") == "major" else "category"
            category_scope = {"major": row.get("major_category") or ""}
            if scope == "category":
                category_scope["minor"] = row.get("minor_category") or ""
            target = row.get("target_path") or ""
        if not target:
            continue
        identity = (version.version, scope, target, (category_scope or {}).get("major", ""), (category_scope or {}).get("minor", ""))
        if identity in seen:
            continue
        seen.add(identity)
        result.append({
            "version": version.version,
            "created_at": version.created_at.isoformat() if version.created_at else "",
            "source_task_id": version.source_task_id or "",
            "source_path": row.get("source_path") or source,
            "target_path": target,
            "mapping_scope": scope,
            "category_scope": category_scope,
        })
        if len(result) >= limit:
            break
    return result


def value_override_key(context: dict) -> str:
    return str(context.get("value_override_key") or normalize_sku(context.get("sku")))


def apply_value_overrides(parameters, overrides: dict, sku: str) -> list[Parameter]:
    values = overrides.get(normalize_sku(sku), {})
    if not isinstance(values, dict):
        raise ValueError("参数值修改的 SKU 无效")
    values = {source.casefold(): value for source, value in values.items()}
    parsed = [item if isinstance(item, Parameter) else Parameter.model_validate(item) for item in parameters]
    return [item.model_copy(update={"参数值": values.get(parameter_key(item).casefold(), item.参数值)}) for item in parsed]


def resolve_parameters(
    db: Session,
    parameters: Iterable[Parameter | dict[str, Any]],
    *,
    context: str = "",
    snapshot: dict[str, Any] | None = None,
    category_scope: tuple[str, str] | None = None,
    sku: str = "",
) -> MappingResolution:
    parsed = apply_value_overrides(parameters, (snapshot or {}).get("value_overrides") or {}, sku)
    if (snapshot or {}).get("meeting_parameters") is not None:
        from features.field_review.meeting_review_service import cached_parameters
        resolved = cached_parameters(parsed, snapshot, category_scope)
        decisions = [{"source_path": parameter_key(item), "target_path": parameter_key(item),
                      "action": "map", "retained": True, "value": item.参数值,
                      "group_id": f"category:{':'.join(category_scope or ())}:{parameter_key(item).casefold()}"}
                     for item in resolved]
        return MappingResolution(parameters=resolved, new_paths=[], collisions=[], removals=[], decisions=decisions,
                                 targets_by_source={parameter_key(item).casefold(): parameter_key(item) for item in resolved})
    if (snapshot or {}).get("value_splits"):
        from features.field_review.value_split_service import split_parameters
        parsed = split_parameters(parsed, snapshot["value_splits"])
    discarded = {str(path).casefold() for path in (snapshot or {}).get("discarded_source_paths", [])}
    discard_decisions = [{
        "source_path": normalize_full_path(parameter_key(item)),
        "value": item.参数值, "target_path": "", "action": "discard",
        "retained": False, "reason": "本任务舍弃",
    } for item in parsed if normalize_full_path(parameter_key(item)).casefold() in discarded]
    parsed = [item for item in parsed if normalize_full_path(parameter_key(item)).casefold() not in discarded]
    corrections = {
        str(source or "").casefold(): normalize_full_path(target)
        for source, target in ((snapshot or {}).get("path_corrections") or {}).items()
    }
    if corrections:
        corrected: list[Parameter] = []
        for parameter in parsed:
            original = normalize_full_path(parameter_key(parameter))
            target = corrections.get(original.casefold())
            if target:
                primary, secondary, name = parse_parameter_path(target)
                parameter = parameter.model_copy(update={
                    "一级": primary,
                    "二级": secondary,
                    "参数名称": name,
                })
            corrected.append(parameter)
        parsed = corrected
    by_source: dict[str, list[Parameter]] = defaultdict(list)
    display_by_key: dict[str, str] = {}
    for parameter in parsed:
        path = normalize_full_path(parameter_key(parameter))
        by_source[path.casefold()].append(parameter)
        display_by_key[path.casefold()] = path
    for key, items in by_source.items():
        if len(items) <= 1:
            continue
        values = {str(item.参数值) for item in items}
        if len(values) > 1:
            raise DuplicateSourcePathError(display_by_key[key], [str(item.参数值) for item in items], context)
        # 防御性兼容：调用方可能绕过 Markdown 解析而直接传入参数。
        # 同路径同值时只保留首条，避免后续映射和溯源产生重复证据。
        by_source[key] = [items[0]]

    if snapshot is None:
        members = db.query(SimilarityGroupMember).options(
            joinedload(SimilarityGroupMember.group)
        ).filter(
            SimilarityGroupMember.source_key.in_(list(by_source)),
            SimilarityGroupMember.status == ACTIVE,
        ).all()
    else:
        members = [
            SimpleNamespace(
                id=str(item["id"]),
                group_id=str(item["group_id"]),
                source_key=str(item["source_key"]),
                priority=item.get("priority"),
                group=SimpleNamespace(
                    status=ACTIVE,
                    target_key=str(item["target_key"]),
                    target_path=str(item["target_path"]),
                    action=str(item.get("action") or ACTION_MAP),
                    delete_reason=str(item.get("delete_reason") or ""),
                ),
            )
            for item in snapshot.get("members") or []
            if str(item.get("source_key") or "") in by_source
        ]
    member_by_source = {item.source_key: item for item in members if item.group.status == ACTIVE}
    if category_scope and all(category_scope):
        major, minor = category_scope
        if snapshot is None:
            scoped_rules = db.query(CategoryMappingRule).filter(
                CategoryMappingRule.major_category == major,
                CategoryMappingRule.status == ACTIVE,
            ).all()
            scoped_rules = [rule for rule in scoped_rules if (
                (rule.scope_level == "major" and not rule.minor_category)
                or (rule.scope_level == "minor" and rule.minor_category == minor)
            )]
            scoped_rules = [{
                "id": rule.id, "source_key": rule.source_key, "mode": rule.mode,
                "target_key": rule.target_key or "", "target_path": rule.target_path or "",
                "action": rule.action, "priority": rule.priority,
                "scope_level": rule.scope_level or "minor",
            } for rule in scoped_rules]
        else:
            scoped_rules = [
                rule for rule in snapshot.get("category_rules") or []
                if rule.get("major_category") == major and (
                    (rule.get("scope_level", "minor") == "major" and not rule.get("minor_category"))
                    or (rule.get("scope_level", "minor") == "minor" and rule.get("minor_category") == minor)
                )
            ]
        scoped_rules.sort(key=lambda rule: 0 if rule.get("scope_level") == "major" else 1)
        effective_rules: dict[str, dict[str, Any]] = {}
        for rule in scoped_rules:
            source_key = str(rule.get("source_key") or "")
            if source_key and rule.get("mode") != "inherit":
                effective_rules[source_key] = rule
        for source_key, rule in effective_rules.items():
            if source_key not in by_source:
                continue
            target_path = str(rule.get("target_path") or "")
            target_key = str(rule.get("target_key") or target_path.casefold())
            disabled = rule.get("mode") == "disabled"
            if disabled:
                target_path, target_key = display_by_key[source_key], source_key
            member_by_source[source_key] = SimpleNamespace(
                id=f"category:{rule['id']}",
                group_id=(
                    f"major:{major}:{target_key}"
                    if rule.get("scope_level") == "major"
                    else f"category:{major}:{minor}:{target_key}"
                ),
                source_key=source_key,
                priority=None if disabled else rule.get("priority"),
                group=SimpleNamespace(
                    status=ACTIVE,
                    target_key=target_key,
                    target_path=target_path,
                    action=ACTION_MAP if disabled else str(rule.get("action") or ACTION_MAP),
                    delete_reason="大类规则" if rule.get("scope_level") == "major" else "小类专属规则",
                ),
            )
        for rule in effective_rules.values():
            if rule.get("mode") != "override" or str(rule.get("action") or ACTION_MAP) != ACTION_MAP:
                continue
            target_path = str(rule.get("target_path") or "")
            target_key = str(rule.get("target_key") or target_path.casefold())
            if not target_key or target_key not in by_source or target_key in effective_rules:
                continue
            member_by_source[target_key] = SimpleNamespace(
                id=f"category-target:{rule['id']}",
                group_id=(
                    f"major:{major}:{target_key}"
                    if rule.get("scope_level") == "major"
                    else f"category:{major}:{minor}:{target_key}"
                ),
                source_key=target_key,
                priority=None,
                group=SimpleNamespace(
                    status=ACTIVE,
                    target_key=target_key,
                    target_path=target_path,
                    action=ACTION_MAP,
                    delete_reason="",
                ),
            )
    known_keys = set(member_by_source)
    new_paths = [display_by_key[key] for key in by_source if key not in known_keys]
    grouped: dict[str, list[tuple[Parameter, SimilarityGroupMember]]] = defaultdict(list)
    passthrough: list[Parameter] = []
    removals: list[dict[str, Any]] = list(discard_decisions)
    decisions: list[dict[str, Any]] = list(discard_decisions)
    for key, items in by_source.items():
        member = member_by_source.get(key)
        if not member:
            passthrough.extend(items)
            continue
        if (member.group.action or ACTION_MAP) == ACTION_DELETE:
            reason = member.group.delete_reason or "命中全局删除规则"
            removals.append({
                "source_path": display_by_key[key],
                "value": items[0].参数值,
                "target_path": "",
                "winner_source_path": "",
                "group_id": member.group_id,
                "action": ACTION_DELETE,
                "reason": reason,
            })
            decisions.append({
                "source_path": display_by_key[key],
                "value": items[0].参数值,
                "target_path": "",
                "group_id": member.group_id,
                "priority": None,
                "action": ACTION_DELETE,
                "retained": False,
                "reason": reason,
            })
            continue
        grouped[member.group.target_key].append((items[0], member))

    resolved: list[Parameter] = list(passthrough)
    collisions: list[dict[str, Any]] = []
    targets_by_source = {
        key: display_by_key[key]
        for key in by_source
        if key not in known_keys
    }
    for candidates in grouped.values():
        target_path = candidates[0][1].group.target_path
        winner: tuple[Parameter, SimilarityGroupMember] | None = None
        canonical = [item for item in candidates if item[1].source_key == item[1].group.target_key]
        if canonical:
            winner = canonical[0]
            reason = "原始结果已包含标准目标路径"
        elif len(candidates) == 1:
            winner = candidates[0]
            reason = "唯一来源映射"
        elif len({str(item[0].参数值).strip() for item in candidates}) == 1:
            winner = candidates[0]
            reason = "多个来源值相同，自动合并"
        else:
            ranked = [item for item in candidates if item[1].priority is not None]
            if ranked and len([item for item in ranked if item[1].priority == min(entry[1].priority for entry in ranked)]) > 1:
                collisions.append({"group_id": next((item[1].group_id for item in candidates if item[1].group_id.startswith("category:")), candidates[0][1].group_id),
                                   "target_path": target_path, "sources": [{"source_path": parameter_key(parameter), "value": parameter.参数值,
                                   "member_id": member.id, "priority": member.priority} for parameter, member in candidates],
                                   "reason": "多个来源的最高优先级并列，请调整当前范围的优先级"})
                continue
            if ranked:
                winner = min(ranked, key=lambda item: int(item[1].priority or 0))
                reason = f"人工优先级 {winner[1].priority} 胜出"
            else:
                collisions.append({
                    "group_id": next((item[1].group_id for item in candidates if item[1].group_id.startswith("category:")), candidates[0][1].group_id),
                    "target_path": target_path,
                    "sources": [{
                        "source_path": parameter_key(parameter),
                        "value": parameter.参数值,
                        "member_id": member.id,
                        "priority": member.priority,
                    } for parameter, member in candidates],
                    "reason": "多个来源映射到同一目标且均未设置优先级",
                })
                continue
        assert winner is not None
        primary, secondary, name = parse_parameter_path(target_path)
        resolved.append(winner[0].model_copy(update={"一级": primary, "二级": secondary, "参数名称": name}))
        targets_by_source[normalize_full_path(parameter_key(winner[0])).casefold()] = target_path
        decisions.append({
            "source_path": normalize_full_path(parameter_key(winner[0])),
            "value": winner[0].参数值,
            "target_path": target_path,
            "group_id": winner[1].group_id,
            "priority": winner[1].priority,
            "action": ACTION_MAP,
            "retained": True,
            "reason": reason,
        })
        for parameter, member in candidates:
            if member.id == winner[1].id:
                continue
            removals.append({
                "source_path": parameter_key(parameter),
                "value": parameter.参数值,
                "target_path": target_path,
                "winner_source_path": parameter_key(winner[0]),
                "reason": reason,
            })
            decisions.append({
                "source_path": normalize_full_path(parameter_key(parameter)),
                "value": parameter.参数值,
                "target_path": target_path,
                "group_id": member.group_id,
                "priority": member.priority,
                "action": ACTION_MAP,
                "retained": False,
                "winner_source_path": normalize_full_path(parameter_key(winner[0])),
                "reason": reason,
            })
    return MappingResolution(
        resolved,
        sorted(new_paths),
        collisions,
        removals,
        targets_by_source,
        decisions,
    )
