"""小组是成员小类规则的批量编辑与任务继承入口，不保存另一套正式规则。"""
import hashlib
import json
from collections import defaultdict

from schemas.task import CategoryMappingRule, CategoryRecommendationGroup, ProductDetailCategoryOrder
from features.field_review.category_recommendation_groups import serialize
from features.field_review.category_rules_service import category_field_rules
from features.field_review.field_ordering_service import merge_field_order
from features.field_review.similarity_group_service import (
    MappingVersionConflict, commit_changes, current_mapping_version, normalize_full_path,
)
from features.shared.parameter_path import parse_parameter_path


def group_baseline(db):
    groups = [serialize(row) for row in db.query(CategoryRecommendationGroup).order_by(CategoryRecommendationGroup.id).all()]
    scopes = {(group["major"], minor) for group in groups for minor in group["minors"]}
    rules = sorted((row.id, row.updated_at.isoformat() if row.updated_at else "")
                   for row in db.query(CategoryMappingRule).all()
                   if (row.major_category, row.minor_category) in scopes)
    orders = sorted((row.major_category, row.minor_category, row.version)
                    for row in db.query(ProductDetailCategoryOrder).all()
                    if (row.major_category, row.minor_category) in scopes)
    return hashlib.sha256(json.dumps([groups, rules, orders], ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def apply_group_snapshot(db, snapshot):
    """将一致的同组规则投影为当前小类的临时规则，冲突投影只用于阻止自动继承。"""
    groups = [serialize(row) for row in db.query(CategoryRecommendationGroup).order_by(CategoryRecommendationGroup.id).all()]
    donors = defaultdict(list)
    for row in db.query(CategoryMappingRule).filter_by(scope_level="minor", status="active", mode="override").all():
        donors[(row.major_category, row.minor_category)].append(row)
    locals_by_key = {(row["major_category"], row["minor_category"], row["source_key"]): row
                     for row in snapshot["category_rules"] if row.get("scope_level", "minor") == "minor"}
    candidates = defaultdict(dict)
    for group in groups:
        for minor in group["minors"]:
            for peer in group["minors"]:
                if peer == minor:
                    continue
                for row in donors[(group["major"], peer)]:
                    key = (group["major"], minor, row.source_key)
                    candidate = candidates[key].setdefault(row.id, {
                        "minor": peer, "source_path": row.source_path, "target_path": row.target_path,
                        "action": row.action, "priority": row.priority, "groups": [],
                    })
                    candidate["groups"].append({"id": group["id"], "name": group["name"]})
    projected = []
    replaced = set()
    for key, values in candidates.items():
        local = locals_by_key.get(key)
        if local and local["mode"] in {"override", "disabled"}:
            continue
        sources = list(values.values())
        choices = {(row["action"], normalize_full_path(row["target_path"]).casefold(), row["priority"]) for row in sources}
        conflict = len(choices) != 1
        first = sources[0]
        source = first["source_path"]
        target = source if conflict else first["target_path"]
        projected.append({
            "id": "group:" + hashlib.sha256("\x1f".join(key).encode()).hexdigest(),
            "major_category": key[0], "minor_category": key[1], "scope_level": "minor", "origin": "group",
            "source_path": source, "source_key": key[2], "target_path": target, "target_key": target.casefold(),
            "mode": "disabled" if conflict else "override", "action": "map" if conflict else first["action"],
            "priority": None if conflict else first["priority"], "group_sources": sources, "group_conflict": conflict,
            "underlying_rule_id": (local or {}).get("id", ""),
            "updated_at": (local or {}).get("updated_at", ""),
        })
        replaced.add(key)
    snapshot["category_rules"] = [row for row in snapshot["category_rules"]
                                  if (row["major_category"], row["minor_category"], row["source_key"]) not in replaced] + projected
    snapshot["group_baseline"] = group_baseline(db)
    return snapshot


def inherited_group_order(db, major, minor, paths):
    """只采用共同字段上的一致顺序，剩余字段交给现有层级排序合并。"""
    own = db.query(ProductDetailCategoryOrder).filter_by(major_category=major, minor_category=minor).first()
    if own and json.loads(own.paths_json):
        return {"paths": paths, "sources": [], "conflict": False}
    peers = set()
    for group in db.query(CategoryRecommendationGroup).filter_by(major=major).all():
        members = json.loads(group.minors_json)
        if minor in members:
            peers.update(set(members) - {minor})
    allowed = {path.casefold() for path in paths}
    sources = []
    for row in db.query(ProductDetailCategoryOrder).filter_by(major_category=major).order_by(ProductDetailCategoryOrder.minor_category).all():
        if row.minor_category not in peers:
            continue
        saved = json.loads(row.paths_json)
        projected = [path for path in saved if path.casefold() in allowed]
        if projected:
            sources.append({"minor": row.minor_category, "paths": projected, "version": row.version})
    if not sources:
        return {"paths": paths, "sources": [], "conflict": False}
    common = set.intersection(*({path.casefold() for path in row["paths"]} for row in sources))
    sequences = {tuple(path.casefold() for path in row["paths"] if path.casefold() in common) for row in sources}
    conflict = len(sequences) > 1
    preferred = [path for path in sources[0]["paths"] if path.casefold() in common]
    return {"paths": paths if conflict else merge_field_order(paths, preferred), "sources": sources, "conflict": conflict}


def group_workbench(db, group_id):
    group = db.get(CategoryRecommendationGroup, group_id)
    if not group:
        raise ValueError("小类分组不存在，请重新选择")
    group = serialize(group)
    members = {minor: category_field_rules(db, group["major"], minor, include_unobserved=True) for minor in group["minors"]}
    by_source = defaultdict(list)
    for minor, data in members.items():
        for row in data["items"]:
            by_source[row["source_path"].casefold()].append({**row, "minor": minor})
    items = []
    for variants in by_source.values():
        choices = {(row["mode"], row["action"], row["target_path"].casefold(), row["priority"]) for row in variants}
        mixed = len(choices) > 1
        first = variants[0]
        items.append({**first, "mixed": mixed, "member_rules": variants,
                      **({"target_path": "", "action": "map", "mode": "inherit", "priority": None} if mixed else {})})
    paths = merge_field_order(list(dict.fromkeys(path for data in members.values() for path in data["order"]["paths"])), [])
    return {"group": group, "members": members, "version": current_mapping_version(db),
            "group_baseline": group_baseline(db), "items": items,
            "member_orders": [{"minor": minor, "paths": data["order"]["paths"]} for minor, data in members.items()],
            "order_mixed": len({tuple(data["order"]["paths"]) for data in members.values()}) > 1,
            "order": {"paths": paths, "version": 0},
            "order_versions": {minor: data["order"]["version"] for minor, data in members.items()},
            "global_order_version": next(iter(members.values()))["global_order_version"]}


def _validate_order(paths):
    if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
        raise ValueError("排序必须是字段路径数组")
    normalized = [normalize_full_path(path) for path in paths]
    if len({path.casefold() for path in normalized}) != len(normalized):
        raise ValueError("排序包含重复字段")
    seen, previous = set(), None
    for path in normalized:
        block = parse_parameter_path(path)[:2]
        if block != previous:
            if block in seen:
                raise ValueError("同一一级、二级下的字段必须保持连续")
            seen.add(block)
            previous = block
    return normalized


def save_group_changes(db, group_id, body, *, preview):
    """预览和确认执行同一事务路径；预览最后回滚，不留下正式变更。"""
    from features.product_detail.product_detail_service import save_category_order
    from features.detail_catalog.detail_path_index_service import schedule_path_index_rebuild
    try:
        current = group_workbench(db, group_id)
        if body.get("expected_version") != current["version"] or body.get("group_baseline") != current["group_baseline"]:
            raise MappingVersionConflict("分组或规则已更新，请重新加载并预览")
        minors = body.get("minors")
        if not isinstance(minors, list) or not minors or len(set(minors)) != len(minors) or not set(minors).issubset(current["group"]["minors"]):
            raise ValueError("请选择有效且不重复的成员小类")
        versions = body.get("order_versions") or {}
        if any(versions.get(minor) != current["order_versions"][minor] for minor in minors):
            raise MappingVersionConflict("成员排序已更新，请重新加载并预览")
        if body.get("expected_global_order_version") != current["global_order_version"]:
            raise MappingVersionConflict("全局排序已更新，请重新加载并预览")
        edits = body.get("changes", [])
        if not isinstance(edits, list) or not all(isinstance(row, dict) for row in edits):
            raise ValueError("规则修改必须是对象数组")
        sources = [normalize_full_path(row.get("source_path")) for row in edits]
        if len({path.casefold() for path in sources}) != len(sources):
            raise ValueError("同一原字段只能提交一次修改")
        changes, differences = [], []
        for minor in minors:
            before = {row["source_path"].casefold(): row for row in current["members"][minor]["items"]}
            for row, source in zip(edits, sources):
                edit = {key: row.get(key) for key in ("mode", "action", "target_path", "priority")}
                changes.append({**edit, "operation": "set_category_rule", "major": current["group"]["major"],
                                "minor": minor, "scope_level": "minor", "source_path": source})
                old = before.get(source.casefold())
                differences.append({"minor": minor, "source_path": source,
                                    "before": {key: old.get(key) for key in edit} if old else None, "after": edit})
        result = commit_changes(db, expected_version=current["version"], changes=changes, action="group_category_rules", commit=False)
        order_differences = []
        if "paths" in body or body.get("reset_order"):
            union = _validate_order(body.get("paths", []))
            for minor in minors:
                data = category_field_rules(db, current["group"]["major"], minor, include_unobserved=True)
                if body.get("reset_order"):
                    row = db.query(ProductDetailCategoryOrder).filter_by(major_category=current["group"]["major"], minor_category=minor).first()
                    if row:
                        row.paths_json, row.version = "[]", row.version + 1
                        db.flush()
                    ordered = category_field_rules(db, current["group"]["major"], minor, include_unobserved=True)["order"]["paths"]
                else:
                    allowed = {path.casefold() for path in data["order"]["paths"]}
                    ordered = [path for path in union if path.casefold() in allowed]
                    if {path.casefold() for path in ordered} != allowed:
                        raise ValueError(f"排序遗漏 {minor} 的有效字段，请先保存规则并重新加载")
                    ordered = save_category_order(db, current["group"]["major"], minor, ordered,
                                                 expected_version=versions[minor], expected_global_order_version=current["global_order_version"], commit=False)["paths"]
                order_differences.append({"minor": minor, "before": current["members"][minor]["order"]["paths"], "after": ordered})
        response = {**result, "differences": differences, "order_differences": order_differences}
        if preview:
            db.rollback()
        else:
            db.commit()
            if changes:
                schedule_path_index_rebuild()
        return response
    except Exception:
        db.rollback()
        raise
