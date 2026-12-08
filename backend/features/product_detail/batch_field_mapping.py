"""参数图正文的原字段取值与小类映射。"""

import json
from collections import defaultdict

from features.detail_catalog.detail_path_index_service import active_mapping_map
from features.shared.parameter_matcher import cell_text
from schemas.task import CategoryMappingRule, DetailSkuParameter, TaskConfigSnapshot


def decision_key(category, source_path):
    return json.dumps([list(category), "field", source_path], ensure_ascii=False, separators=(",", ":"))


from .data_source import from_source


@from_source
def mapped_sources(db, record, columns, discarded=()):
    category = tuple(record.get("category") or ())
    mapping = active_mapping_map(db, category if len(category) == 2 else None)
    chart_rules = {}
    if len(category) == 2:
        chart_rules = dict(db.query(CategoryMappingRule.source_key, CategoryMappingRule.target_path)
            .join(TaskConfigSnapshot, TaskConfigSnapshot.task_id == CategoryMappingRule.source_task_id)
            .filter(CategoryMappingRule.major_category == category[0], CategoryMappingRule.minor_category == category[1],
                    CategoryMappingRule.scope_level == "minor", CategoryMappingRule.mode == "override",
                    CategoryMappingRule.action == "map", CategoryMappingRule.status == "active",
                    TaskConfigSnapshot.task_type == "product_detail_batch").all())
    decisions = record.get("field_decisions", {})
    available = {path.casefold(): path for path in columns}
    sources = {}
    rows = db.query(DetailSkuParameter).filter_by(sku=record.get("mapping_sku") or record["sku"])
    for row in rows.order_by(DetailSkuParameter.position):
        source = row.source_path
        key = source.casefold()
        if key in discarded or key in sources:
            continue
        action, target = mapping.get(key, ("", ""))
        chart_target = chart_rules.get(key)
        decision = decisions.get(decision_key(category, source))
        if action == "delete" or decision == "":
            continue
        target = chart_target or decision or (target if action == "map" else None) or row.standard_path_override or available.get(key)
        if target:
            sources[key] = {"source_path": source, "target_path": available.get(target.casefold(), target),
                            "source_position": row.position, "value": cell_text(row.parameter_value),
                            "edited": bool(chart_target)}
    return list(sources.values())


def body_selection(sources, columns, record):
    """同一目标只选择来源顺序最早的值，保留飞书快照供写回校验。"""
    groups = defaultdict(list)
    for source in sources:
        groups[source["target_path"]].append(source)
    refresh = set(record.get("remapped_body_targets", ()))
    available = set(columns)
    hidden = set(record.get("colored_paths", ())) | set(record.get("reference_values", ()))
    selected, missing, protected = {}, [], []
    for target, group in groups.items():
        if target in hidden or not (len(group) > 1 or target in refresh or any(row["edited"] for row in group)):
            continue
        value = min(group, key=lambda row: row["source_position"])["value"]
        if target not in available or value.strip() in {"", "-", "—", "–"}:
            if target in record["values"] or any(row["value"].strip() for row in group):
                missing.append(target)
        else:
            selected[target] = value
        protected.append(target)
    return selected, protected, missing
