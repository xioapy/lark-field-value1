"""将 OTDR 大类规则收回小类，并修正光功率计字段路径。默认只预演。"""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

from database import SessionLocal, engine
from schemas.task import CategoryMappingRule, Task, TaskConfigSnapshot
from features.field_review.mapping_review_v5_service import load_mapping_review, mapping_category_scope
from features.field_review.similarity_group_service import (
    _category_rule_json, _change, _next_version, current_mapping_version,
    resolve_parameters, runtime_mapping_snapshot,
)
from features.detail_catalog.detail_path_index_service import invalidate_path_index, schedule_path_index_rebuild
from features.workflow.field_workflow_executor import order_review_path
from features.field_review.mapping_review_v5_service import mapping_review_v5_path
from features.shared.parameter_path import parse_parameter_path


MAJOR = "仪器仪表"
OTDR = "OTDR"
METER = "光功率计"
OTDR_TASK = "0d771e9e-3564-40c6-8dc7-40e602d8f396"
METER_TASK = "66d298e5-5e0f-4232-be67-8e261b965aac"
TARGETS = {
    "工作温度": "技术参数.基本信息.工作温度",
    "存储温度": "技术参数.基本信息.存储温度",
    "尺寸": "技术参数.基本信息.尺寸",
    "仪表净重": "技术参数.基本信息.仪表净重",
    "显示屏": "技术参数.基本信息.显示屏",
    "电源供应": "技术参数.基本信息.电源供应",
    "附件清单": "技术参数.基本信息.产品清单",
}
OLD_TARGETS = {
    "技术参数.环境适应性.工作温度",
    "技术参数.环境适应性.存储温度",
    "技术参数.物理特性.尺寸",
    "技术参数.包装规格.仪表净重",
    "技术参数.包装规格.附件清单",
    "技术参数.其他参数.显示屏",
    "技术参数.其他参数.电源供应",
}


def _meter_target(source: str, current: str) -> str:
    # 旧规则曾把「工作温度」误映射为「附件清单」。按原字段语义纠正。
    if source == "产品参数.产品参数.工作温度":
        return TARGETS["工作温度"]
    return TARGETS.get(parse_parameter_path(current)[-1], current)


def _backup(destination: Path) -> None:
    if destination.exists():
        raise ValueError(f"备份目录已存在：{destination}")
    destination.mkdir(parents=True)
    with sqlite3.connect(engine.url.database) as source, sqlite3.connect(destination / "tasks.db") as target:
        source.backup(target)
    for path in (mapping_review_v5_path(METER_TASK), order_review_path(METER_TASK)):
        shutil.copy2(path, destination / path.name)


def migrate(*, expected_version: int, apply: bool, backup: Path | None = None) -> dict:
    review = load_mapping_review(METER_TASK)
    if review.get("status") != "completed":
        raise ValueError("光功率计字段映射审核尚未完成")
    with SessionLocal() as db:
        task = db.get(Task, METER_TASK)
        snapshot = db.query(TaskConfigSnapshot).filter_by(task_id=METER_TASK).one()
        if task.status != "awaiting_review" or snapshot.task_type != "sku_field_review":
            raise ValueError("光功率计任务不在字段排序待审核状态")
        actual = current_mapping_version(db)
        if actual != expected_version:
            raise ValueError(f"映射版本已变化：预期 V{expected_version}，当前 V{actual}")
        rules = db.query(CategoryMappingRule).filter_by(major_category=MAJOR).all()
        major_by_key = {row.source_key: row for row in rules if row.scope_level == "major"}
        minor_by_scope = {(row.minor_category, row.source_key): row for row in rules if row.scope_level == "minor"}
        otdr_rules = [row for row in rules if row.scope_level == "major" and row.status == "active"
                      and row.source_task_id == OTDR_TASK]
        meter_rules = [row for row in rules if row.scope_level == "major" and row.status == "active"
                       and row.source_task_id == METER_TASK]
        if len(otdr_rules) != 162:
            raise ValueError(f"OTDR 大类规则数量已变化：{len(otdr_rules)}")
        if len(meter_rules) != 75:
            raise ValueError(f"光功率计大类规则数量已变化：{len(meter_rules)}")
        if apply:
            if backup is None:
                raise ValueError("正式执行必须指定全新备份目录")
            _backup(backup)

        desired_meter: dict[str, tuple[str, CategoryMappingRule | None]] = {}
        for major in meter_rules:
            existing_minor = minor_by_scope.get((METER, major.source_key))
            effective_target = (existing_minor.target_path if existing_minor and existing_minor.mode == "override"
                                else major.target_path)
            desired_meter[major.source_path] = (_meter_target(major.source_path, effective_target), major)
        for context in review["contexts"]:
            result = resolve_parameters(db, context["parameters"], snapshot=review["mapping_snapshot"],
                                        category_scope=mapping_category_scope(db, context), context=str(context["sku"]), sku=str(context["sku"]))
            for source, target in result.targets_by_source.items():
                if target in OLD_TARGETS or (source == "技术参数.基本信息.功能"):
                    desired_meter[source] = (_meter_target(source, target), major_by_key.get(source.casefold()))
        version = _next_version(db, expected_version=expected_version,
                                action="instrument_minor_scope_repair",
                                summary={"otdr_major": len(otdr_rules), "meter_major": len(meter_rules),
                                         "meter_sources": len(desired_meter)},
                                source_task_id=METER_TASK)
        counts = {"otdr_archived": 0, "otdr_minor_created": 0, "otdr_minor_preserved": 0,
                  "meter_major_archived": 0, "meter_minor_changed": 0}

        def save(row: CategoryMappingRule, before: dict | None) -> None:
            row.updated_at = datetime.now()
            db.flush()
            _change(db, version, "category_rule", row.id, before, _category_rule_json(row))

        for major in otdr_rules:
            minor = minor_by_scope.get((OTDR, major.source_key))
            if minor:
                if minor.status != "active":
                    raise ValueError(f"OTDR 现有小类规则已归档：{major.source_path}")
                if minor.mode == "inherit":
                    before_minor = _category_rule_json(minor)
                    minor.mode = "override"
                    minor.target_path, minor.target_key = major.target_path, major.target_key
                    minor.action = major.action
                    save(minor, before_minor)
                counts["otdr_minor_preserved"] += 1
            else:
                minor = CategoryMappingRule(
                    major_category=MAJOR, minor_category=OTDR, scope_level="minor", origin="manual",
                    source_path=major.source_path, source_key=major.source_key, mode="override",
                    target_path=major.target_path, target_key=major.target_key, action=major.action,
                    priority=major.priority, status="active", source_task_id=OTDR_TASK,
                    first_sku=major.first_sku, hit_count=major.hit_count,
                    source_file=major.source_file, first_parameter_value=major.first_parameter_value,
                )
                db.add(minor)
                save(minor, None)
                counts["otdr_minor_created"] += 1
            before = _category_rule_json(major)
            major.origin, major.status = "auto", "archived"
            save(major, before)
            counts["otdr_archived"] += 1

        for source, (target, sample) in sorted(desired_meter.items()):
            key = source.casefold()
            major = major_by_key.get(key)
            if major and major.status == "active":
                if major.source_task_id not in {OTDR_TASK, METER_TASK}:
                    raise ValueError(f"存在其他来源的大类规则，请人工检查：{source}")
                before = _category_rule_json(major)
                major.origin, major.status = "auto", "archived"
                save(major, before)
                counts["meter_major_archived"] += 1
            minor = minor_by_scope.get((METER, key))
            before = _category_rule_json(minor) if minor else None
            if not minor:
                minor = CategoryMappingRule(major_category=MAJOR, minor_category=METER,
                                            source_path=source, source_key=key)
                db.add(minor)
                minor_by_scope[(METER, key)] = minor
            minor.scope_level, minor.origin, minor.mode = "minor", "manual", "override"
            minor.target_path, minor.target_key = target, target.casefold()
            minor.action, minor.status, minor.priority = "map", "active", None
            minor.source_task_id = METER_TASK
            if sample and not minor.first_sku:
                minor.first_sku, minor.hit_count = sample.first_sku, sample.hit_count
                minor.source_file, minor.first_parameter_value = sample.source_file, sample.first_parameter_value
            save(minor, before)
            counts["meter_minor_changed"] += 1

        db.flush()
        new_snapshot = runtime_mapping_snapshot(db)
        final_paths: set[str] = set()
        for context in review["contexts"]:
            result = resolve_parameters(db, context["parameters"], snapshot=new_snapshot,
                                        category_scope=mapping_category_scope(db, context), context=str(context["sku"]), sku=str(context["sku"]))
            if result.new_paths or result.collisions:
                raise ValueError(f"重新映射未通过：{context['sku']}，新路径 {result.new_paths}，冲突 {result.collisions}")
            final_paths.update(".".join((p.一级, p.二级, p.参数名称)) for p in result.parameters)
        if final_paths & OLD_TARGETS:
            raise ValueError(f"旧目标仍在当前任务：{sorted(final_paths & OLD_TARGETS)}")
        if "技术参数.基本信息.产品清单" not in final_paths:
            raise ValueError("产品清单未进入基本信息")
        invalidate_path_index(db, categories={(MAJOR, OTDR), (MAJOR, METER)})
        result = {"version": version, **counts, "meter_paths": sorted(final_paths)}
        if apply:
            db.commit()
            schedule_path_index_rebuild()
        else:
            db.rollback()
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-version", type=int, required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--backup", type=Path)
    args = parser.parse_args()
    print(json.dumps(migrate(expected_version=args.expected_version, apply=args.apply,
                             backup=args.backup), ensure_ascii=False, indent=2))
