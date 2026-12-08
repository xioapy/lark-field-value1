"""Read-only evidence for field mapping reviews and Codex queries."""

from __future__ import annotations

from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from config import settings
from features.detail_catalog.detail_path_index_service import effective_category_map
from features.field_review.similarity_group_service import (
    MappingVersionConflict,
    commit_changes,
    current_mapping_version,
)
from features.review_data.mapping_excel import normalize_mapping_path
from features.shared.parameter_path import parse_parameter_path
from schemas.task import CategoryMappingRule, DetailSkuParameter, SimilarityGroupMember


IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
MAX_IMAGE_BYTES = 25 * 1024 * 1024
MAX_MARKDOWN_BYTES = 1024 * 1024


def _path(value: str) -> str:
    path = normalize_mapping_path(value)
    if len(parse_parameter_path(path)) != 3:
        raise ValueError("需要完整的一级/二级/参数名称路径")
    return path


def _offset(cursor: str) -> int:
    if not cursor:
        return 0
    if not cursor.isdecimal() or len(cursor) > 10:
        raise ValueError("分页游标无效")
    return int(cursor)


def _page(items: list[dict[str, Any]], cursor: str, limit: int) -> dict[str, Any]:
    start = _offset(cursor)
    selected = items[start:start + limit]
    return {
        "total": len(items),
        "items": selected,
        "next_cursor": str(start + limit) if start + limit < len(items) else None,
    }


def _contains_link(path: Path) -> bool:
    """Reject symlinks and Windows junctions in the file or any ancestor."""
    if ".." in path.parts:
        return True
    current = path.absolute()
    while True:
        try:
            linked = current.is_symlink() or getattr(current, "is_junction", lambda: False)()
        except OSError:
            return True
        if linked:
            return True
        if current.parent == current:
            return False
        current = current.parent


def _task_artifact_dirs(task_id: str) -> tuple[Path | None, Path | None]:
    """Legacy Markdown has a fixed task ID directory; newer tasks have one named directory."""
    if not task_id or Path(task_id).name != task_id or task_id in {".", ".."}:
        return None, None
    if _contains_link(settings.TASKS_DIR):
        return None, None
    tasks_root = settings.TASKS_DIR.resolve()
    try:
        matches = [path for path in tasks_root.iterdir()
                   if path.is_dir() and path.name.endswith(f"_{task_id}")
                   and not _contains_link(path)
                   and path.resolve().is_relative_to(tasks_root)]
    except OSError:
        return None, None
    task_dir = matches[0] if len(matches) == 1 else None
    legacy_markdown_dir = tasks_root / f"{task_id}_extraction_markdown"
    try:
        legacy_owned = (legacy_markdown_dir.is_dir() and not _contains_link(legacy_markdown_dir)
                        and legacy_markdown_dir.resolve().is_relative_to(tasks_root))
    except OSError:
        legacy_owned = False
    if not legacy_owned:
        legacy_markdown_dir = None
    return task_dir, legacy_markdown_dir


def _safe_artifact(
    path: Path | None, *, roots: tuple[Path | None, ...],
    suffixes: set[str], max_bytes: int,
) -> Path | None:
    if path is None or path.suffix.casefold() not in suffixes:
        return None
    try:
        if _contains_link(path):
            return None
        resolved = path.resolve()
        if not any(root is not None and not _contains_link(root)
                   and resolved.is_relative_to(root.resolve()) for root in roots):
            return None
        if not resolved.is_file():
            return None
        if resolved.stat().st_size > max_bytes:
            return None
    except OSError:
        return None
    return resolved


def evidence_artifact_path(row: DetailSkuParameter, kind: str) -> Path | None:
    """Resolve only files owned by this evidence row and the configured tasks directory."""
    source = Path(row.source_file) if row.source_file else None
    task_dir, legacy_markdown_dir = _task_artifact_dirs(row.source_task_id)
    if kind == "image":
        return _safe_artifact(source, roots=(task_dir,), suffixes=IMAGE_SUFFIXES,
                              max_bytes=MAX_IMAGE_BYTES)
    if kind != "markdown":
        raise ValueError("证据文件类型无效")
    direct = _safe_artifact(source, roots=(task_dir, legacy_markdown_dir),
                            suffixes={".md"}, max_bytes=MAX_MARKDOWN_BYTES)
    if direct:
        return direct
    if _safe_artifact(source, roots=(task_dir,), suffixes=IMAGE_SUFFIXES,
                      max_bytes=MAX_IMAGE_BYTES) is None:
        return None
    for candidate in (
        task_dir / "json" / "manifest.json" if task_dir else None,
        legacy_markdown_dir / "manifest.json" if legacy_markdown_dir else None,
    ):
        manifest = _safe_artifact(candidate, roots=(task_dir, legacy_markdown_dir),
                                  suffixes={".json"}, max_bytes=MAX_MARKDOWN_BYTES)
        if not manifest:
            continue
        try:
            entries = json.loads(manifest.read_text(encoding="utf-8")).get("images") or []
        except (OSError, ValueError, TypeError):
            continue
        matches = [entry for entry in entries if isinstance(entry, dict) and
                   str(entry.get("image_name") or "").casefold() == source.name.casefold()]
        if len(matches) != 1 or not matches[0].get("markdown_file"):
            continue
        filename = str(matches[0]["markdown_file"])
        if Path(filename).name != filename:
            continue
        markdown_dir = manifest.parent.parent / "markdown" if manifest.parent.name == "json" else manifest.parent
        markdown = _safe_artifact(markdown_dir / filename, roots=(task_dir, legacy_markdown_dir),
                                   suffixes={".md"}, max_bytes=MAX_MARKDOWN_BYTES)
        if markdown:
            return markdown
    return None


def field_inventory(
    db: Session, *, scope: str = "all", major: str = "", minor: str = "",
    query: str = "", cursor: str = "", limit: int = 50,
) -> dict[str, Any]:
    if scope not in {"all", "global", "persistent", "major", "minor", "observed"}:
        raise ValueError("字段范围无效")
    if minor and not major:
        raise ValueError("筛选小类时必须指定大类")
    needle = query.strip().casefold()
    rows: list[dict[str, Any]] = []
    if scope in {"all", "global", "persistent"}:
        members = db.query(SimilarityGroupMember).options(joinedload(SimilarityGroupMember.group)).filter_by(status="active").all()
        for member in members:
            group = member.group
            if group.status != "active":
                continue
            member_scope = "persistent" if group.is_persistent else "global"
            if scope not in {"all", member_scope}:
                continue
            if needle and needle not in member.source_key and needle not in group.target_key:
                continue
            rows.append({
                "source_path": member.source_path, "source_key": member.source_key,
                "scope": member_scope, "major": "", "minor": "",
                "target_path": group.target_path, "action": group.action or "map",
                "group_id": group.id, "member_id": member.id, "rule_id": "",
                "is_persistent": bool(group.is_persistent), "hit_count": int(member.hit_count or 0),
            })
    if scope in {"all", "major", "minor"}:
        rules = db.query(CategoryMappingRule).filter_by(status="active").all()
        for rule in rules:
            rule_scope = rule.scope_level or "minor"
            if rule_scope not in {"major", "minor"} or scope not in {"all", rule_scope}:
                continue
            if major and rule.major_category != major:
                continue
            if minor and (rule_scope != "minor" or rule.minor_category != minor):
                continue
            if needle and needle not in rule.source_key and needle not in (rule.target_key or ""):
                continue
            rows.append({
                "source_path": rule.source_path, "source_key": rule.source_key,
                "scope": rule_scope, "major": rule.major_category,
                "minor": rule.minor_category if rule_scope == "minor" else "",
                "target_path": rule.target_path or "", "action": rule.action or "map",
                "mode": rule.mode, "origin": rule.origin or "manual",
                "group_id": "", "member_id": "", "rule_id": rule.id,
                "is_persistent": False, "hit_count": int(rule.hit_count or 0),
            })
    if scope in {"all", "observed"}:
        categories = effective_category_map(db)
        active_members = db.query(SimilarityGroupMember).options(joinedload(SimilarityGroupMember.group)).filter_by(status="active").all()
        global_keys = {member.source_key for member in active_members if member.group.status == "active"}
        active_rules = db.query(CategoryMappingRule).filter_by(status="active").all()
        major_rules = {(rule.source_key, rule.major_category) for rule in active_rules
                       if rule.scope_level == "major" and rule.mode != "inherit"}
        minor_rules = {(rule.source_key, rule.major_category, rule.minor_category) for rule in active_rules
                       if rule.scope_level == "minor" and rule.mode != "inherit"}
        observed: dict[tuple[str, str, str], dict[str, Any]] = {}
        for source_path, sku in db.query(DetailSkuParameter.source_path, DetailSkuParameter.sku).all():
            category = categories.get(sku, ("", ""))
            key = source_path.casefold()
            if (major and category[0] != major) or (minor and category[1] != minor):
                continue
            if needle and needle not in key:
                continue
            if key in global_keys or (key, category[0]) in major_rules or (key, *category) in minor_rules:
                continue
            observation_key = (key, *category)
            if observation_key not in observed:
                observed_id = sha256("\0".join(observation_key).encode("utf-8")).hexdigest()[:20]
                observed[observation_key] = {
                    "source_path": source_path, "source_key": key,
                    "scope": "observed", "major": category[0], "minor": category[1],
                    "target_path": "", "action": "unmapped", "group_id": "",
                    "member_id": "", "rule_id": "", "observed_id": observed_id,
                    "is_persistent": False, "hit_count": 0,
                }
            observed[observation_key]["hit_count"] += 1
        rows.extend(observed.values())
    rows.sort(key=lambda row: (row["source_key"], row["scope"], row["major"], row["minor"], row["rule_id"] or row["member_id"]))
    return {"version": current_mapping_version(db), **_page(rows, cursor, limit)}


def field_evidence(
    db: Session, *, source_path: str, major: str = "", minor: str = "",
    cursor: str = "", limit: int = 50,
) -> dict[str, Any]:
    source = _path(source_path)
    if minor and not major:
        raise ValueError("筛选小类时必须指定大类")
    categories = effective_category_map(db)
    catalog = db.query(DetailSkuParameter).filter(
        func.lower(DetailSkuParameter.source_path) == source.casefold(),
    ).order_by(DetailSkuParameter.sku, DetailSkuParameter.position, DetailSkuParameter.id).all()
    items = []
    rows_by_id: dict[str, DetailSkuParameter] = {}
    for row in catalog:
        category = categories.get(row.sku, ("", ""))
        if (major and category[0] != major) or (minor and category[1] != minor):
            continue
        rows_by_id[row.id] = row
        items.append({
            "evidence_id": row.id, "source_path": row.source_path, "sku": row.sku,
            "major": category[0], "minor": category[1],
            "parameter_value": row.parameter_value or "",
            "source_task_id": row.source_task_id or "",
            "source_table_name": row.source_table_name or "",
            "source_file": row.source_file or "",
            "historical_standard_path_override": row.standard_path_override or "",
            "catalog_override_may_affect_display": bool(row.standard_path_override),
        })
    page = _page(items, cursor, limit)
    for item in page["items"]:
        row = rows_by_id[item["evidence_id"]]
        prefix = f"/api/field-mapping-groups/evidence/{row.id}"
        image = evidence_artifact_path(row, "image")
        markdown = evidence_artifact_path(row, "markdown")
        item.update({
            "image_available": image is not None,
            "image_url": f"{prefix}/image" if image else "",
            "markdown_available": markdown is not None,
            "markdown_url": f"{prefix}/markdown" if markdown else "",
        })
    return {"version": current_mapping_version(db), "source_path": source, **page}


def effective_field_mapping(db: Session, *, source_path: str, major: str, minor: str) -> dict[str, Any]:
    source = _path(source_path)
    major, minor = major.strip(), minor.strip()
    if not major or not minor:
        raise ValueError("必须指定大类和小类")
    key = source.casefold()
    layers: list[dict[str, Any]] = []
    member = db.query(SimilarityGroupMember).options(joinedload(SimilarityGroupMember.group)).filter_by(source_key=key, status="active").first()
    if member and member.group.status == "active":
        group = member.group
        layers.append({
            "scope": "persistent" if group.is_persistent else "global", "mode": "override",
            "target_path": group.target_path, "action": group.action or "map",
            "group_id": group.id, "member_id": member.id, "rule_id": "", "active": True,
        })
    rules = db.query(CategoryMappingRule).filter_by(major_category=major, source_key=key, status="active").all()
    for level in ("major", "minor"):
        rule = next((item for item in rules if (item.scope_level or "minor") == level and item.minor_category == ("" if level == "major" else minor)), None)
        if not rule:
            continue
        for layer in layers:
            if layer["active"] and rule.mode != "inherit":
                layer["active"] = False
        layers.append({
            "scope": level, "mode": rule.mode,
            "target_path": source if rule.mode == "disabled" else rule.target_path or "",
            "action": "map" if rule.mode == "disabled" else rule.action or "map",
            "group_id": "", "member_id": "", "rule_id": rule.id,
            "active": rule.mode != "inherit",
        })
    selected = next((layer for layer in reversed(layers) if layer["active"]), None)
    effective = {
        "scope": selected["scope"] if selected else "unmapped",
        "mode": selected["mode"] if selected else "unmapped",
        "target_path": selected["target_path"] if selected else "",
        "action": selected["action"] if selected else "unmapped",
    }
    return {"version": current_mapping_version(db), "source_path": source,
            "major": major, "minor": minor, "basis": "current_rules_preview",
            "layers": layers, "effective": effective}


def _snapshot_index(snapshot: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], dict[tuple[str, str, str], dict[str, Any]]]:
    members = {row["source_key"]: row for row in snapshot["members"]}
    rules = {(row["source_key"], row["major_category"], row["minor_category"]): row
             for row in snapshot["category_rules"]}
    return members, rules


def _snapshot_result(
    index: tuple[dict[str, dict[str, Any]], dict[tuple[str, str, str], dict[str, Any]]],
    source_path: str, category: tuple[str, str],
) -> tuple[str, str, str, str]:
    members, rules = index
    key = source_path.casefold()
    member = members.get(key)
    result = (
        "persistent" if member["is_persistent"] else "global",
        "override", member["action"], member["target_path"],
    ) if member else ("unmapped", "unmapped", "unmapped", "")
    major, minor = category
    for level, rule_key in (("major", (key, major, "")), ("minor", (key, major, minor))):
        rule = rules.get(rule_key)
        if not rule or rule["scope_level"] != level or rule["mode"] == "inherit":
            continue
        result = (level, rule["mode"],
                  "map" if rule["mode"] == "disabled" else rule["action"],
                  source_path if rule["mode"] == "disabled" else rule["target_path"])
    return result


def preview_field_impact(db: Session, *, expected_version: int, changes: list[dict[str, Any]]) -> dict[str, Any]:
    current = current_mapping_version(db)
    if current != expected_version:
        raise MappingVersionConflict(f"全局映射版本已从 {expected_version} 更新为 {current}，请刷新后重试")
    empty_impact = {
        "impact_basis": "current_rules_by_effective_category_not_catalog_display",
        "matched_source_sku_count": 0, "affected_source_paths": [],
        "affected_sku_count": 0, "affected_skus": [], "affected_categories": [],
    }
    if not changes:
        return {"version": current, "valid": True, "conflicts": [], **empty_impact}
    try:
        result = commit_changes(db, expected_version=expected_version, changes=changes, dry_run=True)
    except MappingVersionConflict:
        raise
    except ValueError as error:
        return {"version": current, "valid": False, "conflicts": [str(error)], **empty_impact}
    before, after = result["before"], result["after"]
    affected_keys: set[str] = set()
    for name in ("members", "category_rules"):
        old = {row["id"]: row for row in before[name]}
        new = {row["id"]: row for row in after[name]}
        for item_id in old.keys() | new.keys():
            if old.get(item_id) != new.get(item_id):
                for item in (old.get(item_id), new.get(item_id)):
                    if item:
                        affected_keys.add(item["source_key"])
    catalog = db.query(DetailSkuParameter.sku, DetailSkuParameter.source_path).all()
    categories = effective_category_map(db)
    before_index, after_index = _snapshot_index(before), _snapshot_index(after)
    matched_skus = {sku for sku, path in catalog if path.casefold() in affected_keys}
    skus = sorted({sku for sku, path in catalog if path.casefold() in affected_keys and
                   _snapshot_result(before_index, path, categories.get(sku, ("", ""))) !=
                   _snapshot_result(after_index, path, categories.get(sku, ("", "")))})
    counts = Counter(categories[sku] for sku in skus if sku in categories)
    return {
        "version": current, "valid": True, "conflicts": [],
        "affected_source_paths": sorted(affected_keys),
        "impact_basis": "current_rules_by_effective_category_not_catalog_display",
        "matched_source_sku_count": len(matched_skus),
        "affected_sku_count": len(skus), "affected_skus": skus[:100],
        "affected_categories": [
            {"major": major, "minor": minor, "sku_count": count}
            for (major, minor), count in sorted(counts.items())
        ],
    }
