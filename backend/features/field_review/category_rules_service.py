"""大类、小类工作台的规则与字段顺序查询。"""
from features.field_review.similarity_group_service import current_mapping_version


def category_field_rules(db, major: str, minor: str = "", level: str = "minor", *, include_unobserved: bool = False):
    from schemas.task import CategoryMappingRule, SimilarityGroupMember, DetailSkuParameter
    from features.detail_catalog.detail_path_index_service import effective_category_map
    from sqlalchemy.orm import joinedload
    from features.product_detail.product_detail_service import load_category_order
    from features.field_review.global_field_order_service import global_field_order
    globals_by_key = {row.source_key: row for row in db.query(SimilarityGroupMember).options(joinedload(SimilarityGroupMember.group)).filter_by(status="active").all() if row.group.status == "active"}
    if level == "minor" and not minor.strip():
        raise ValueError("小类规则必须指定小类")
    major_by_key = {row.source_key: row for row in db.query(CategoryMappingRule).filter_by(
        major_category=major, minor_category="", scope_level="major", status="active",
    ).all()}
    locals_by_key = major_by_key if level == "major" else {row.source_key: row for row in db.query(CategoryMappingRule).filter_by(
        major_category=major, minor_category=minor, scope_level="minor", status="active",
    ).all()}
    categories = effective_category_map(db)
    skus = [sku for sku, scope in categories.items() if scope[0] == major and (level == "major" or scope[1] == minor)]
    scoped_skus = set(skus)
    catalog = db.query(DetailSkuParameter).filter(DetailSkuParameter.sku.in_(skus)).all() if skus else []
    observed = {row.source_path.casefold(): row.source_path for row in catalog}
    catalog_samples = {}
    catalog_hits = {}
    for row in catalog:
        key = row.source_path.casefold()
        catalog_samples.setdefault(key, row)
        catalog_hits[key] = catalog_hits.get(key, 0) + 1
    # 小类工作台只管理该小类 SKU 的字段。详情字段目录是首选证据；对于正在
    # 审核/排序、尚未回填目录的 SKU，规则或全局成员记录的首个 SKU 也可作为
    # 归属证据。这样不会因为历史规则存在而展示其他小类的字段，也不会把有
    # 已保存排序任务、但尚未建目录的小类误判为没有相似组。
    evidenced_rule_keys = {
        rule.source_key for rule in locals_by_key.values()
        if rule.first_sku and rule.first_sku in scoped_skus
    }
    evidenced_member_keys = {
        member.source_key for member in globals_by_key.values()
        if member.first_sku and member.first_sku in scoped_skus
    }
    keys = (observed.keys() | evidenced_rule_keys | evidenced_member_keys) if level == "minor" else locals_by_key.keys()
    if include_unobserved:
        keys = set(keys) | set(locals_by_key)
    rows = []
    for key in keys:
        member, rule, major_rule = globals_by_key.get(key), locals_by_key.get(key), major_by_key.get(key)
        sample = catalog_samples.get(key)
        override = rule is not None and rule.mode in {"override", "disabled"}
        inherited = major_rule if level == "minor" and major_rule and major_rule.mode in {"override", "disabled"} else None
        if inherited:
            base_target = inherited.source_path if inherited.mode == "disabled" else inherited.target_path
            base_action = "map" if inherited.mode == "disabled" else inherited.action
            base_priority = None if inherited.mode == "disabled" else inherited.priority
        else:
            base_target = member.group.target_path if member else observed.get(key, rule.source_path if rule else "")
            base_action = member.group.action if member else "map"
            base_priority = member.priority if member else None
        rows.append({"source_path": rule.source_path if rule else major_rule.source_path if major_rule else member.source_path if member else observed[key],
                     "present_in_catalog": key in observed,
                     "global_target_path": member.group.target_path if member else "", "global_action": member.group.action if member else "",
                     "global_priority": member.priority if member else None,
                     "inherited_target_path": base_target, "inherited_action": base_action,
                     "inherited_priority": base_priority,
                     "target_path": rule.source_path if override and rule.mode == "disabled" else rule.target_path if override else base_target,
                     "action": rule.action if override and rule.mode != "disabled" else base_action,
                     "priority": rule.priority if override else base_priority,
                     "scope_level": level, "origin": rule.origin if rule else "inherited",
                     "inherited_scope": "major" if inherited else "persistent" if member and member.group.is_persistent else "global" if member else "",
                     "first_sku": (
                         rule.first_sku if rule and rule.first_sku
                         else major_rule.first_sku if major_rule and major_rule.first_sku
                         else member.first_sku if member and member.first_sku
                         else sample.sku if sample else ""
                     ) or "",
                     "hit_count": int((
                         rule.hit_count if rule and rule.hit_count
                         else major_rule.hit_count if major_rule and major_rule.hit_count
                         else member.hit_count if member and member.hit_count
                         else catalog_hits.get(key, 0)
                     ) or 0),
                     "source_file": (
                         rule.source_file if rule and rule.source_file
                         else major_rule.source_file if major_rule and major_rule.source_file
                         else member.source_file if member and member.source_file
                         else sample.source_file if sample else ""
                     ) or "",
                     "first_parameter_value": (
                         rule.first_parameter_value if rule and rule.first_parameter_value
                         else major_rule.first_parameter_value if major_rule and major_rule.first_parameter_value
                         else member.first_parameter_value if member and member.first_parameter_value
                         else sample.parameter_value if sample else ""
                     ) or "",
                     "mode": rule.mode if override else "inherit"})
    if level == "major":
        return {"version": current_mapping_version(db), "items": sorted(rows, key=lambda row: (row["target_path"] or "", row["source_path"])), "order": None,
                "global_order_version": global_field_order(db)["version"]}
    order = global_field_order(db)
    category_order = load_category_order(db, major, minor, order["selected_paths"])
    effective_paths = {row["source_path"] if row["mode"] == "disabled" else row["target_path"] for row in rows if (row["mode"] == "disabled" or row["action"] == "map") and row["target_path"]}
    active_targets = {path.casefold() for path in effective_paths}
    catalog_overrides = {row.standard_path_override for row in catalog if row.standard_path_override and not (locals_by_key.get(row.source_path.casefold()) and locals_by_key[row.source_path.casefold()].mode in {"override", "disabled"})}
    active_targets.update(path.casefold() for path in catalog_overrides)
    category_order["paths"] = [path for path in category_order["paths"] if path.casefold() in active_targets]
    known_order = {path.casefold() for path in category_order["paths"]}
    category_order["paths"].extend(sorted({path for path in effective_paths | catalog_overrides if path.casefold() not in known_order}))
    from features.field_review.field_ordering_service import merge_field_order
    category_order["paths"] = merge_field_order(category_order["paths"], [])
    return {"version": current_mapping_version(db), "items": sorted(rows, key=lambda row: (row["target_path"] or "", row["source_path"])),
            "order": category_order, "global_order_version": order["version"]}
