"""将已入库的原始字段登记到各小类，保留现有小类规则。"""
from database import SessionLocal
from schemas.task import CategoryMappingRule, DetailSkuParameter
from features.detail_catalog.detail_path_index_service import effective_category_map
from features.field_review.similarity_group_service import commit_changes, current_mapping_version, runtime_mapping_snapshot


def backfill(db):
    categories = effective_category_map(db)
    known = {(row.major_category, row.minor_category, row.source_key)
             for row in db.query(CategoryMappingRule).all()}
    members = {row["source_key"]: row for row in runtime_mapping_snapshot(db)["members"]}
    changes = []
    for row in db.query(DetailSkuParameter).order_by(DetailSkuParameter.source_completed_at.desc(), DetailSkuParameter.position):
        scope = categories.get(row.sku)
        if not scope:
            continue
        key = (*scope, row.source_path.casefold())
        if key in known:
            continue
        known.add(key)
        member = members.get(key[2], {})
        changes.append({"operation": "set_category_rule", "major": scope[0], "minor": scope[1],
                        "source_path": row.source_path, "mode": "inherit",
                        "target_path": member.get("target_path") or row.source_path,
                        "action": member.get("action") or "map", "first_sku": row.sku,
                        "source_file": row.source_file or "", "first_parameter_value": row.parameter_value or ""})
    return commit_changes(db, expected_version=current_mapping_version(db), changes=changes,
                          action="backfill_category_fields")


if __name__ == "__main__":
    with SessionLocal() as db:
        print(backfill(db))
